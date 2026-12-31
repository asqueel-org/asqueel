"""Cached fetch: a query materialized server side by ``owner:name`` and read by pages.

The result tables live in schema ``_asql_`` and are recorded in the catalog
table ``_asql_cached_fetch``; both exist when the model declares the db-level
option ``cachedFetch``. Every write runs on the separate session
``_asql_cached_fetch`` and is committed there: the caller's session is never
committed.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone

from .common import split_names
from .contracts import ResultColumn, UnsupportedFeatureError
from .projected_relations import ColumnOrigin, common_relation, forward_edge
from ._legacy_sql import split_sql
from .environment import environment_arguments
from .errors import TransactionStateError

SCHEMA = '_asql_'
CATALOG = '_asql_._asql_cached_fetch'
SESSION = '_asql_cached_fetch'
_MAX_NAME_BYTES = 63
_NEGATED_OWNERS = re.compile(r'^\s*!\s*\((?P<owners>.*)\)\s*$')


def split_destination(destinationName):
    """``(owner, name)`` of ``'owner:name'``, split at the first ``:``."""
    if not isinstance(destinationName, str) or ':' not in destinationName:
        raise ValueError(f"destinationName must be 'owner:name', not {destinationName!r}")
    owner, name = destinationName.split(':', 1)
    if not owner or not name:
        raise ValueError(f"destinationName {destinationName!r} needs an owner and a name")
    if any(char in owner for char in ',()') or owner.startswith('!') or owner != owner.strip():
        raise ValueError(f"destinationName {destinationName!r}: an owner may not contain ',', '(', ')', "
                         "start with '!' nor start or end with a space")
    return owner, name


def _safe(text):
    return ''.join(char if char.isalnum() or char == '_' else '_' for char in text)


def physical_name(prefix, owner, name):
    """``<prefix><owner>_<name>``; beyond 63 bytes the name becomes the first 12 hex of its SHA-256.

    When the owner part alone is too long it is cut, by bytes, never the digest.
    """
    safe = _safe(f'{prefix}{owner}_{name}')
    if len(safe.encode('utf-8')) <= _MAX_NAME_BYTES:
        return safe
    digest = hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]
    head = _safe(f'{prefix}{owner}_').encode('utf-8')[:_MAX_NAME_BYTES - len(digest)]
    return head.decode('utf-8', 'ignore') + digest


def check_enabled(db):
    """Raise unless the model declares ``cachedFetch`` and the backend supports it."""
    if 'cached_fetch' not in db.adapter.capabilities:
        raise UnsupportedFeatureError(f'{db.adapter.dialect}: cached fetch is not available')
    if db.model.table(CATALOG) is None:
        raise UnsupportedFeatureError('cached fetch needs the db-level option cachedFetch()')


def _catalog_row(db, key):
    rows = db.table(CATALOG).query(where='$id = :key', key=key).fetch()
    return dict(rows[0]) if rows else None


def _locked_row(session, key):
    """The catalog row of ``key``, read under the lock that serializes the writers of ``key``.

    On SQLite the locked read begins the transaction (``BEGIN IMMEDIATE``), so
    the DDL that follows joins it.
    """
    lock = session.adapter.cached_fetch_lock()
    if lock is not None:
        session.execute(lock, {'key': key}).close()
    rows = session.table(CATALOG).query(where='$id = :key', key=key, for_update=True).fetch()
    return dict(rows[0]) if rows else None


def _columns(session, sqltable):
    """``[(name, is_text)]`` of a cached table, as the database reports them."""
    cursor = session.execute(session.adapter.table_columns_sql(), {'schema': SCHEMA, 'table': sqltable})
    rows = cursor.fetchall()
    cursor.close()
    return [(row[0], bool(row[1])) for row in rows]


@contextmanager
def _separate_session(db):
    """The separate session on the target of ``db`` for the block; reads use it too, closed after each one.

    On PostgreSQL a read in the caller's open transaction would keep a lock
    on the cached table that a later replacement in the same call waits for.
    The shared AsqueelDb has no ``currentEnv`` of a call, and an open session
    of that name would be committed and closed by the cached fetch: both raise.
    """
    if db is db.shared:
        raise TransactionStateError('The shared AsqueelDb holds no connection; use db.open()')
    found = db._call_sessions.get(SESSION)
    if found is not None and not found._closed:
        raise TransactionStateError(f'session {SESSION!r} is reserved to the cached fetch')
    # The channel belongs to the call of db, also when db is not the current ContextDb.
    with db._as_current():
        session = db.shared._session(SESSION, target=db._target)
    try:
        yield session
    except BaseException:
        # The block failed: the rollback is the expected outcome, not a warning.
        session._close(warn=False)
        raise
    session._close(warn=True)


def _qualified(db, table):
    return f'{db.adapter.adaptSqlName(SCHEMA)}.{db.adapter.adaptSqlName(table)}'


def _drop(session, *tables):
    for table in tables:
        session.execute(f'DROP TABLE IF EXISTS {_qualified(session, table)}').close()


def _numbered_select(query, compiled):
    """Wrap the exact prepared statement. Only order by names exposed by it.

    A hidden key or computed sort expression cannot be re-evaluated in the
    wrapper. In that case enumerate the input stream in its existing order.
    """
    adapter = query.db.adapter
    model = query.table.model
    options = query._options
    grouped = any(options.get(k) is not None for k in ('group_by', 'rollup', 'cube', 'grouping_sets'))
    distinct = options.get('distinct')
    order = options.get('order_by')
    if order is None and not (grouped or distinct or query._source is not None):
        order = model.attributes.get('order_by')
    names = {field.name for field in compiled.columns}
    if '_sortidx' in names:
        raise ValueError('Cached fetch reserves the output name _sortidx')
    if '_rowidx' in names:
        raise ValueError('Cached fetch reserves the output name _rowidx')

    def exposed(key):
        if not key.startswith('$'):
            return key if key in names else None
        source = f'{query.table.fullname}.{key[1:]}'
        matches = [f.name for f in compiled.columns if f.source == source]
        return matches[0] if len(matches) == 1 else None

    def reference(name):
        return f't0.{adapter.adaptSqlName(name)}'

    terms = []
    # Only simple projected sort terms can be repeated safely. Do not copy
    # raw SQL, expression parameters or references to inner relation aliases.
    for term in order.split(',') if order else ():
        match = re.fullmatch(r'(\$?\w+)((?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?)',
                             term.strip(), re.I)
        name = exposed(match[1]) if match else None
        if not name:
            terms = []
            break
        terms.append(reference(name) + match[2])
    else:
        if grouped or distinct:
            terms.extend(reference(f.name) for f in compiled.columns)
        elif model.pkey and query._source is None:
            for key in model.physical_columns(model.pkey):
                name = exposed('$' + key)
                if name:
                    terms.append(reference(name))
    window = 'ORDER BY ' + ', '.join(terms) if terms else ''
    return (f'SELECT t0.*, row_number() OVER ({window}) - 1 AS "_rowidx" '
            f'FROM (\n{compiled.sql}\n) AS t0')


def create(query, compiled, owner, name):
    """Materialize ``compiled`` (the original SELECT on ``tablename``) as ``owner:name``; return its row count.

    An existing ``owner:name`` is replaced; a concurrent writer of the same
    key waits for it. The work runs on the separate session, on the target
    of ``db``, and is committed there.
    """
    db, tablename = query.db, query.table.fullname
    key = f'{owner}:{name}'
    sqltable = physical_name('p', owner, name)
    adapter = db.adapter
    params = {**compiled.params, **environment_arguments(compiled.environment_keys, db.environment_snapshot())}
    numbered = _numbered_select(query, compiled)
    ctas = replace(compiled, sql=adapter.create_table_as(SCHEMA, sqltable, numbered),
                   params=params, environment_keys=(), columns=(), evaluateBagColumns=())
    index = adapter.create_unique_index(SCHEMA, sqltable, '_rowidx')
    user = db.currentUser
    with _separate_session(db) as session:
        _locked_row(session, key)
        catalog = session.table(CATALOG)
        taken = catalog.query(columns='$id', where='$sqltable = :sqltable AND $id <> :key',
                              sqltable=sqltable, key=key).fetch()
        if taken:
            raise ValueError(f'cached fetch {key!r}: table {sqltable!r} already belongs to {taken[0]["id"]!r}')
        catalog.sql_delete({'id': key})
        # The computed names, not the catalog's: a table left without its row is replaced too.
        _drop(session, sqltable, physical_name('s', owner, name))
        session.execute(ctas).close()
        session.execute(index).close()
        cursor = session.execute(f'SELECT count(*) FROM {_qualified(session, sqltable)}')
        rowcount = cursor.fetchall()[0][0]
        cursor.close()
        cursor = session.execute(f'SELECT * FROM {_qualified(session, sqltable)} WHERE 1=0')
        physical = [(column[0], False) for column in cursor.description]
        cursor.close()
        projection = _projection(query, compiled, physical)
        catalog.sql_insert({
            'projection': json.dumps(projection, ensure_ascii=False),
            'id': key, 'owner': owner, 'name': name, 'tablename': tablename, 'sqlschema': SCHEMA,
            'sqltable': sqltable, 'rowcount': rowcount, 'created': datetime.now(timezone.utc),
            'user': None if user is None else str(user),
        })
        session.commit()
    return rowcount


def cleanup(db, owner):
    """Drop the cached fetches of ``owner`` (or of every other owner, ``'!(...)'``): tables and catalog rows.

    Only the rows read under lock are deleted, so a fetch created meanwhile
    keeps its table and its row. The work runs on the separate session, on
    the target of ``db``, and is committed there.
    """
    if not isinstance(owner, str):
        raise ValueError(f"owner must be 'foo,bar' or '!(foo,bar)', not {owner!r}")
    match = _NEGATED_OWNERS.match(owner)
    text = match.group('owners') if match else owner
    owners = split_names(text)
    if not owners or any(char in text for char in '!()'):
        raise ValueError(f"owner must be 'foo,bar' or '!(foo,bar)', not {owner!r}")
    check_enabled(db)
    where = '$owner NOT IN :owners' if match else '$owner IN :owners'
    with _separate_session(db) as session:
        catalog = session.table(CATALOG)
        rows = catalog.query(columns='$id, $sqltable, $sort_sqltable', where=where, owners=owners,
                             for_update=True).fetch()
        if rows:
            catalog.query(where='$id IN :ids', ids=[row['id'] for row in rows]).sql_delete()
            _drop(session, *(table for row in rows for table in (row['sqltable'], row['sort_sqltable']) if table))
        session.commit()


class CachedFetch:
    """A cached fetch of a table, read by ``owner:name``; ``table.cached(...)`` builds it."""

    def __init__(self, table, destinationName):
        owner, name = split_destination(destinationName)
        self.table = table
        self.db = table.db
        check_enabled(self.db)
        self.key = f'{owner}:{name}'
        with _separate_session(self.db) as session:
            row = _catalog_row(session, self.key)
            if row is None:
                raise ValueError(f'cached fetch {self.key!r} does not exist')
            self.columns = _columns(session, row['sqltable'])
        if row['tablename'] != table.fullname:
            raise ValueError(f'cached fetch {self.key!r} was created from {row["tablename"]}, not {table.fullname}')
        self.row = row
        if row['sqltable'] != physical_name('p', owner, name) or row['sort_sqltable'] not in (
                None, physical_name('s', owner, name)):
            raise ValueError('Invalid cached table name')
        self._projection = _restore(table, row.get('projection'), self.columns)

    @property
    def metadata(self):
        from copy import deepcopy
        hidden = self._internal()
        return tuple(deepcopy({k: v for k, v in col.items() if k != 'computed'})
                     for col in self._projection if col['name'] not in hidden)

    def _internal(self):
        return {key for field in self._projection for key in field.get('computed', {}).get('hidden', [])}

    def sort(self, order_by):
        """Order the pages by ``order_by`` (plain SQL over the result columns), ties by ``_rowidx``.

        The sort table ``(_sortidx, _rowidx)`` replaces the previous one;
        ``sort(None)`` drops it and restores the original order, keeping the
        active search. The result table is never touched. The work runs on
        the separate session and is committed there.
        """
        if order_by is not None and (not isinstance(order_by, str) or not order_by.strip()):
            raise ValueError(f'sort needs SQL text, not {order_by!r}; sort(None) drops the sort')
        for field in self._projection:
            for step in field.get('computed', {}).get('steps', ()):
                for alias in step['outputs']:
                    if order_by and re.search(r'\b' + re.escape(alias) + r'\b', order_by, re.I):
                        raise ValueError(f'computedColumn {alias} cannot be used in ORDER BY')
        self._rebuild(sort_order_by=order_by)

    def search(self, seed):
        """Keep only the rows whose text columns hold every token of ``seed``; return the new total.

        The match is case-insensitive and ``%`` and ``_`` are literal. The
        active sort is kept; ``search(None)`` clears the filter and returns
        the unfiltered total.
        """
        if seed is not None and (not isinstance(seed, str) or not seed.split()):
            raise ValueError(f'a search seed needs at least one token, not {seed!r}; search(None) clears the search')
        return self._rebuild(search_seed=seed)

    def _search_clause(self, session, seed):
        """``(where, params)`` matching every token of ``seed`` on the text columns joined by a space."""
        columns = [name for name, is_text in self.columns if is_text and name not in self._internal()]
        if not columns:
            raise ValueError(f'cached fetch {self.key!r} has no text column to search')
        adapter = session.adapter
        text = " || ' ' || ".join(f"COALESCE({adapter.adaptSqlName(column)}, '')" for column in columns)
        conditions, params = [], {}
        for position, token in enumerate(seed.split()):
            escaped = token.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            conditions.append(f"{text} ILIKE :__search_{position} ESCAPE '\\'")
            params[f'__search_{position}'] = f'%{escaped}%'
        return ' AND '.join(conditions), params

    def _rebuild(self, **change):
        """Apply ``change`` (sort and seed) to the current catalog row and rebuild its sort table; return the total.

        The sort table is dropped when neither a sort nor a seed is left.
        """
        owner, name = split_destination(self.key)
        sort_sqltable = physical_name('s', owner, name)
        adapter = self.db.adapter
        with _separate_session(self.db) as session:
            row = _locked_row(session, self.key)
            if row is None:
                raise ValueError(f'cached fetch {self.key!r} does not exist')
            row.update(change)
            order_by, seed = row['sort_order_by'], row['search_seed']
            row['sort_sqltable'] = sort_sqltable if order_by is not None or seed is not None else None
            self.columns = _columns(session, row['sqltable'])
            session.table(CATALOG).sql_update({'id': self.key, 'sort_sqltable': row['sort_sqltable'],
                                               'sort_order_by': order_by, 'search_seed': seed})
            _drop(session, sort_sqltable)
            total = row['rowcount']
            if row['sort_sqltable']:
                ordering = f'{order_by}, _rowidx' if order_by is not None else '_rowidx'
                select = (f'SELECT _rowidx, row_number() OVER (ORDER BY {ordering}) - 1 AS _sortidx '
                          f'FROM {_qualified(session, row["sqltable"])}')
                params = {}
                if seed is not None:
                    where, params = self._search_clause(session, seed)
                    select += f' WHERE {where}'
                session.execute(adapter.create_table_as(SCHEMA, sort_sqltable, select), params).close()
                session.execute(adapter.create_unique_index(SCHEMA, sort_sqltable, '_sortidx')).close()
                if seed is not None:
                    cursor = session.execute(f'SELECT count(*) FROM {_qualified(session, sort_sqltable)}')
                    total = cursor.fetchall()[0][0]
                    cursor.close()
            session.commit()
        self.row = row
        return total

    def query(self, columns='*', where=None, order_by=None, start=None, count=None, sqlparams=None,
              *, group_by=None, having=None, limit=None, offset=None, distinct=False, **bindings):
        """Read the current selection. Paging applies to the final result."""
        if (start is not None and offset is not None) or (count is not None and limit is not None):
            raise ValueError('Specify start or offset and count or limit, not both')
        start = offset if offset is not None else (0 if start is None else start)
        count = limit if limit is not None else count
        if type(start) is not int or start < 0:
            raise ValueError('start must be a nonnegative integer')
        if count is not None and (type(count) is not int or count < 1):
            raise ValueError('count must be a positive integer')
        if bindings.get('for_update'):
            raise UnsupportedFeatureError('Cached selections are read-only')
        return CachedQuery(self, dict(columns=columns, where=where, order_by=order_by, group_by=group_by,
                                      having=having, distinct=distinct, sqlparams=sqlparams, **bindings),
                           start, count)


_AGGREGATE = re.compile(r'\b(?:count|sum|min|max|avg|string_agg|array_agg|json_agg|group_concat)\s*\(', re.I)


def _origins(columns):
    return tuple(ColumnOrigin(o['source'], tuple(o['scope'])) if (o := c.get('origin')) else None
                 for c in columns)


def _relations(table, columns):
    model = table.model._model
    origins = _origins(columns)
    for slot, column in enumerate(columns):
        relation = common_relation(model, (origins,), slot)
        if relation is None:
            yield None
            continue
        edge = forward_edge(model, origins[slot].source).attr
        fields = [columns[i]['name'] for i in sorted(relation.local_slots)]
        signature = relation.sql([ResultColumn(c['name']) for c in columns], 'src', 'dst',
                                 table.db.adapter.adaptSqlName)
        yield dict(target=edge['one_relation'].rsplit('.', 1)[0], key=edge['one_relation'], fields=fields,
                   signature=hashlib.sha256(signature.encode()).hexdigest())


def _projection(query, compiled, physical):
    fields = {f.name: f for f in compiled.columns}
    expressions = split_sql(query._options.get('columns') or '*')
    terms = dict(zip(fields, expressions)) if len(fields) == len(expressions) else {}
    columns = []
    for name, text in physical:
        field = fields.get(name, ResultColumn(name, 'T' if text else None))
        kind = 'column' if field.source else 'expression'
        if name == '_rowidx':
            field, kind = ResultColumn(name, 'L'), 'technical'
        elif not field.source and _AGGREGATE.search(terms.get(name, '')):
            kind = 'aggregate'
        columns.append(dict(name=name, dtype=field.dtype, source=field.source, ui=dict(field.ui),
                            origin=asdict(field.origin) if field.origin else None, kind=kind))
        if field.computed:
            columns[-1]['computed'] = field.computed
    for column, relation in zip(columns, _relations(query.table, columns)):
        column['relation'] = relation
    return dict(version=1, columns=columns)


def _restore(table, value, physical):
    if not value:
        # Legacy snapshots carry no proof of origin. Never infer a join from a name.
        return [dict(name=n, dtype='L' if n == '_rowidx' else 'T' if text else None, ui={},
                     source=None, origin=None, relation=None, kind='technical' if n == '_rowidx' else 'expression')
                for n, text in physical]
    data = json.loads(value)
    columns = data['columns']
    if data['version'] != 1 or [c['name'] for c in columns] != [n for n, _ in physical]:
        raise ValueError('Cached projection changed. Recreate the cached fetch')
    for column, relation in zip(columns, _relations(table, columns)):
        if 'relation' in column and column['relation'] != relation:
            raise ValueError('Cached relation changed. Recreate the cached fetch')
        column['relation'] = relation
    return columns


def projected_rows(source, adapter):
    """Expose the same projected relation proof to the Python reference compiler."""
    from ._dependencies import SelectDependencies
    from .read_composition import _Rows
    quote = adapter.adaptSqlName
    columns = source['columns']
    fields = tuple(ResultColumn(c['name'], c['dtype'], c['source'], c['ui']) for c in columns)
    origins = _origins(columns)
    names = ', '.join('r.' + quote(f.name) for f in fields)
    view = f'{quote(SCHEMA)}.{quote(source["physical"])} AS r'
    if source['sort']:
        view += f' JOIN {quote(SCHEMA)}.{quote(source["sort"])} AS s ON s._rowidx=r._rowidx'
        names += ', s._sortidx'
        fields += (ResultColumn('_sortidx', 'L'),)
        origins += (None,)
    return _Rows(f'SELECT {names} FROM {view}', fields, (), (origins,), dependencies=SelectDependencies('cache'))


class CachedQuery:
    """A read-only query on a snapshot. All executions use the separate cache session."""

    def __init__(self, cached, options, start, count):
        self.cached, self.options = cached, options
        self.start, self.size = start, count
        self.row = dict(cached.row)

    def _query(self, db, *, counted=False):
        table = db.table(self.cached.table.fullname)
        source = table.query()
        sort = self.row['sort_sqltable']
        source._cache_source = dict(physical=self.row['sqltable'], sort=sort, columns=self.cached._projection)
        opts = self.options.copy()
        columns = opts['columns']
        if columns.strip() == '*':
            opts['columns'] = ', '.join('$' + n for n, _ in self.cached.columns if n not in self.cached._internal())
        if not counted:
            grouped = (any(opts.get(k) is not None for k in ('group_by', 'rollup', 'cube', 'grouping_sets'))
                       or opts['having'] or opts['distinct'] or _AGGREGATE.search(columns))
            index = '_sortidx' if sort else '_rowidx'
            if not grouped and not opts['order_by']:
                opts['order_by'] = index
                if not opts['where']:
                    # Use the unique numbering index even for very deep pages.
                    opts['where'] = f'{index} >= {self.start}'
                    if self.size is not None:
                        opts['where'] += f' AND {index} < {self.start + self.size}'
                    return source.query(**opts)
            opts.update(limit=self.size, offset=self.start or None)
        else:
            opts['order_by'] = None
        return source.query(**opts)

    def query(self, columns='*', where=None, sqlparams=None, **options):
        """Compose another read over this page, retaining the cache session."""
        if options.get('for_update'):
            raise UnsupportedFeatureError('Cached selections are read-only')
        return _DerivedCachedQuery(self, dict(columns=columns, where=where, sqlparams=sqlparams, **options))

    @property
    def columns(self):
        return self._query(self.cached.db).columns

    @property
    def compiled(self):
        return self._query(self.cached.db).compiled

    @property
    def sqltext(self):
        return self.compiled.sql

    @property
    def sqlparams(self):
        return self.compiled.params

    def _run(self, counted, kwargs):
        with _separate_session(self.cached.db) as session:
            row = _catalog_row(session, self.cached.key)
            if not row or any(row[k] != self.row[k] for k in ('created', 'sort_order_by', 'search_seed')):
                raise ValueError(f'cached fetch {self.cached.key!r} was removed or replaced; call cached() again')
            q = self._query(session, counted=counted)
            q._read_table = self.cached.table
            return q.count(**kwargs) if counted else q.fetch(**kwargs)

    def fetch(self, **kwargs):
        if {'destination', 'destinationName', 'format'} & kwargs.keys():
            raise UnsupportedFeatureError('Cached selections are read-only')
        return self._run(False, kwargs)

    def count(self, **kwargs):
        return self._run(True, kwargs)


class _DerivedCachedQuery(CachedQuery):
    def __init__(self, parent, options):
        self.parent = parent
        self.cached, self.row, self.options = parent.cached, parent.row, options

    def _query(self, db, *, counted=False):
        opts = self.options.copy()
        if counted:
            for name in ('limit', 'offset', 'order_by'):
                opts.pop(name, None)
        return self.parent._query(db).query(**opts)
