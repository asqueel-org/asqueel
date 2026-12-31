"""Live application tables and lazy query intent with the legacy fetch terminals.

Application objects execute through their owning AsqueelDb. They do
not open connections, commit, or emulate legacy selection result objects.
"""
from __future__ import annotations

import json
import re
import sys
import warnings
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime

from genro_bag import Bag
from genro_toolbox import NamedList
from genro_toolbox.uid import get_uuid

from . import cached_fetch
from .bag_column import read_bag_column
from .contracts import UnsupportedFeatureError, UnusedQueryParameterWarning, not_available, refused_property
from .table_behaviors import TableBehaviors
from .attachments import AttachmentMixin
from .numbering import NumberingMixin
from .table_crud import _INTEGER_DTYPES, CrudMixin
from .table_io import read_records, write_rows
from .table_triggers import TriggersMixin
from .write_compiler import _TYPED_TEXT_PARSERS


#: Rows read or written per block by file import and export.
_DATA_BLOCK = 1000
_TRUE_TEXTS = frozenset({'TRUE', 'YES', 'Y', '1'})
_FALSE_TEXTS = frozenset({'FALSE', 'NO', 'N', '0'})


def _adapt_text(name, text, dtype):
    """A text value converted to ``dtype``; text dtypes keep it, an empty text is None."""
    if dtype in ('serial', 'serial4'):
        dtype = 'L'
    if dtype == 'B':
        word = text.strip().upper()
        if word in _TRUE_TEXTS or word in _FALSE_TEXTS:
            return word in _TRUE_TEXTS
    else:
        parser = _TYPED_TEXT_PARSERS.get(dtype)
        if parser is None:
            return text
        if text.strip() == '':
            return None
        try:
            return parser(text.strip())
        except (ValueError, ArithmeticError):
            pass
    if dtype == 'B' and text.strip() == '':
        return None
    raise ValueError(f'column {name!r}: {text!r} is not a {dtype} value')


class RecordNotFoundError(LookupError):
    """No visible row matches the record selector."""


class RecordMultipleRowsError(LookupError):
    """A record selector matched more than one visible row."""


_GROUPING = ('group_by', 'rollup', 'cube', 'grouping_sets')
_SELECT_OPTIONS = frozenset({
    'order_by', 'limit', 'offset', 'exclude_draft', 'exclude_logical_deleted',
    'ignore_partition', 'for_update', 'distinct', *_GROUPING, 'having', 'bagFields',
})
_ALIASES = {
    'excludeDraft': 'exclude_draft',
    'excludeLogicalDeleted': 'exclude_logical_deleted',
    'ignorePartition': 'ignore_partition',
}
_UNSUPPORTED = frozenset({
    'aggregateRows', '_aggregateRows',
    'relationDict', 'joinConditions', 'sqlContextName',
    'addPkeyColumn', 'ignoreTableOrderBy', 'subtable',
    '_storename', 'storename', 'locale', 'mode', 'checkPermissions', 'aliasPrefix',
    'lazy', 'eager', 'virtual_columns', 'ignoreMissing', 'ignoreDuplicate',
})


def _copy(value):
    try:
        return deepcopy(value)
    except Exception as error:
        raise ValueError('Application query and record values must support deepcopy') from error


def _bindings(*sources):
    result = {}
    for source in sources:
        if source is None:
            continue
        if not isinstance(source, Mapping):
            raise TypeError('Query parameters must be mappings')
        duplicates = result.keys() & source.keys()
        if duplicates:
            raise ValueError(f'Duplicate parameter declarations: {sorted(duplicates)}')
        result.update(_copy(dict(source)))
    return result


def _reference(name):
    return '$' + name


class SqlQuery:
    """Query intent compiled once, on first use; :env_* values are read at every execution."""

    @property
    def setJoinCondition(self):
        raise not_available('setJoinCondition')

    def __init__(self, table, options, params, keyword_bindings=()):
        self.table = table
        self.db = table.db
        self._options = _copy(dict(options))
        self._params = _copy(dict(params))
        self._keyword_bindings = tuple(keyword_bindings)
        self._source = None
        self._cte = None
        self._compiled = None
        self._compiled_first_row = None
        self._compiled_count = None
        self._count_environment = None

    def query(self, columns='*', where=None, sqlparams=None, **options_or_bindings):
        """Select from the exposed rows of this query."""
        if isinstance(where, Mapping):
            raise ValueError('Structured filters require a base table, not a projected query')
        result = self.table.query(columns, where, sqlparams, **options_or_bindings)
        result._source = self
        return result

    def _grouped(self, key, dimensions):
        if self._cte or isinstance(self._source, tuple) or hasattr(self, '_cache_source'):
            raise ValueError(f'Call query() before {key}')
        if any(self._options.get(k) is not None for k in _GROUPING):
            raise ValueError('Use only one of group_by, rollup, cube and grouping_sets')
        if self._options.get('for_update'):
            raise UnsupportedFeatureError('for_update is incompatible with grouping')
        result = SqlQuery(self.table, {**self._options, key: dimensions}, self._params, self._keyword_bindings)
        result._source = self._source
        return result

    def rollup(self, dimensions):
        """Return subtotals for each prefix and the grand total."""
        return self._grouped('rollup', dimensions)

    def cube(self, dimensions):
        """Return every combination of dimensions."""
        return self._grouped('cube', dimensions)

    def grouping_sets(self, sets):
        """Group by the requested sets. An empty string requests the grand total."""
        return self._grouped('grouping_sets', sets)

    def cte(self, name, *, materialized=None):
        """Name this SELECT for reuse in a single statement. The original query stays unchanged."""
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise ValueError("Invalid CTE name")
        limit = self.db.compiler.max_name_length
        if limit is not None and len(name) > limit:
            raise ValueError(f"CTE names must be at most {limit} bytes")
        if materialized is not None and not isinstance(materialized, bool):
            raise TypeError("materialized must be True, False or None")
        result = self.query()
        result._cte = (name, materialized)
        return result

    def _combine(self, other, operation):
        if not isinstance(other, SqlQuery):
            raise TypeError(f'{operation} requires a query, not {type(other).__name__}')
        if self.db is not other.db:
            raise ValueError('Set operations require queries on the same session')
        result = SqlQuery(self.table, {}, {})
        result._source = (operation, self, other)
        return result

    def union(self, other):
        """The rows of both queries without duplicates (``UNION``); short form ``self + other``."""
        return self._combine(other, 'UNION')

    def unionAll(self, other):
        """The rows of both queries with all duplicates (``UNION ALL``); short form ``self | other``."""
        return self._combine(other, 'UNION ALL')

    def intersect(self, other):
        """The rows that both queries return (``INTERSECT``); short form ``self & other``."""
        return self._combine(other, 'INTERSECT')

    def except_(self, other):
        """The rows of this query that ``other`` does not return (``EXCEPT``); short form ``self - other``.

        ``except`` is a Python keyword: the trailing underscore follows PEP 8.
        JavaScript and Rust call this method ``except``.
        """
        return self._combine(other, 'EXCEPT')

    # The operators are the short form of the named methods. NotImplemented
    # lets Python try the reflected operator of a value that is not a query.
    def __add__(self, other):
        return self.union(other) if isinstance(other, SqlQuery) else NotImplemented

    def __or__(self, other):
        return self.unionAll(other) if isinstance(other, SqlQuery) else NotImplemented

    def __and__(self, other):
        return self.intersect(other) if isinstance(other, SqlQuery) else NotImplemented

    def __sub__(self, other):
        return self.except_(other) if isinstance(other, SqlQuery) else NotImplemented

    @property
    def compiled(self):
        """The compiled query, built on first access and kept: its SQL text is the one of that compilation."""
        self.table.db  # Reject handles invalidated by an explicit model reload.
        if self._compiled is None:
            self._compiled = self._compile(self.db.compiler.select)
        return self._compiled

    @property
    def columns(self):
        """Ordered result descriptors, available without executing the SELECT."""
        return [dict(name=field.name, dtype=field.dtype, source=field.source,
                     name_long=field.ui.get('name_long'), name_short=field.ui.get('name_short'))
                for field in self.compiled.columns if field.name not in self._hidden()]

    def _hidden(self):
        fields = self.compiled.columns
        return (fields[0].computed or {}).get('hidden', ()) if fields else ()

    def _after_read(self, rows, compiled):
        table = getattr(self, "_read_table", self.table)
        plan = compiled.columns[0].computed if compiled.columns else None
        return _finish_rows(table, rows, plan)

    def _compile(self, terminal, options=None):
        self.table.db
        self.db._check_open()
        options = _copy(self._options if options is None else options)
        if self._source is None:
            query = terminal(self.table.fullname, sqlparams=_copy(self._params), **options)
            self._warn_unused(query.input_parameters)
        else:
            query = self.db.compiler.compose_select(self, options, count=terminal == self.db.compiler.count)
        return query

    def _warn_unused(self, input_parameters):
        unused = sorted(set(self._keyword_bindings) - set(input_parameters))
        if unused:
            # Point the warning at the caller's line, outside the asqueel package.
            frame, stacklevel = sys._getframe(1), 2
            while frame.f_back is not None and frame.f_globals.get('__name__', '').startswith('asqueel.'):
                frame, stacklevel = frame.f_back, stacklevel + 1
            for name in unused:
                warnings.warn(UnusedQueryParameterWarning(
                    f"query keyword {name!r} is not used by the query; "
                    f"its parameters are: {', '.join(input_parameters)}"), stacklevel=stacklevel)

    @property
    def sqltext(self):
        return self.compiled.sql

    @property
    def sqlparams(self):
        """The query parameters; the :env_* values are read at execution, so they are not listed."""
        environment = {self.db.adapter.parameter_name('env_' + key) for key in self.compiled.environment_keys}
        return {name: value for name, value in self.compiled.params.items() if name not in environment}

    def test(self):
        """``(sqltext, sqlparams)`` of the compiled query, as legacy."""
        return self.sqltext, self.sqlparams

    def execute(self, *, sqlparams=None, **bindings):
        return self.db.execute(self._statement(self.compiled, sqlparams, bindings))

    @staticmethod
    def _values(sqlparams, bindings, allowed, collections=()):
        if sqlparams is None and not bindings:
            return {}
        values = _bindings(sqlparams, bindings)
        unknown = values.keys() - set(allowed)
        if unknown:
            raise ValueError(f'Not a rebindable scalar parameter: {sorted(unknown)}')
        for name, value in values.items():
            if isinstance(value, (list, tuple, set, frozenset)):
                if name not in collections:
                    raise ValueError(f'Collection supplied for scalar parameter: {name}')
                values[name] = list(value)
            elif name in collections:
                raise ValueError(f'Not a scalar parameter: {name}, expected a collection')
        return values

    def _statement(self, compiled, sqlparams, bindings):
        """Apply one call's bindings without modifying a retained statement."""
        values = self._values(sqlparams, bindings, compiled.value_parameters, compiled.collection_parameters)
        compiled.require_parameters(values)
        if not values:
            return compiled
        expand = any(k in compiled.collection_parameters for k in values)
        if compiled.parameter_targets:
            values = {target: value for name, value in values.items()
                      for target in compiled.parameter_targets[name]}
        return self.db.adapter.rebind(compiled, values, expand=expand)

    def _rows(self, sqlparams, bindings):
        compiled = self._statement(self.compiled, sqlparams, bindings)
        return self.handleBagColumns(self._fetchall(compiled), compiled)

    def fetch(self, destination=None, format=None, destinationName=None, *, row_factory=NamedList,
              sqlparams=None, **bindings):
        """Return mutable NamedList rows by default, tuples, dicts or ``factory(**columns)``.

        The factory applies only to this read, after decryption and Bag expansion.

        Keyword bindings override scalar or collection placeholders for this execution only.
        Use ``sqlparams`` for names reserved by fetch, such as ``format``.
        Missing placeholders raise ValueError. Pass None explicitly for SQL NULL.
        The compiled SQL and the original parameter values stay unchanged.

        With ``destination`` (a path or an open text stream) the rows are
        written there in blocks from a server-side cursor, as CSV, JSON or
        TYTX by ``format`` or by the file extension, and the row count is
        returned instead of the rows.

        With ``destinationName='owner:name'`` the rows are materialized in
        the database as a cached fetch, read back by ``table.cached()``; the
        row count is returned.
        """
        if row_factory is not NamedList:
            if not callable(row_factory):
                raise TypeError('row_factory must be callable')
            if destination is not None or destinationName is not None:
                raise ValueError('row_factory requires a fetch returning rows')
        if destinationName is not None:
            if destination is not None:
                raise ValueError('destination= and destinationName= are exclusive')
            if format is not None:
                raise ValueError('format= is for destination=, not destinationName=')
            owner, name = cached_fetch.split_destination(destinationName)
            cached_fetch.check_enabled(self.db)
            compiled = self._statement(self.compiled, sqlparams, bindings)
            if any(field.encrypted for field in compiled.columns):
                raise UnsupportedFeatureError("Cached fetch does not preserve encrypted column metadata")
            return cached_fetch.create(self, compiled, owner, name)
        if destination is None and format is not None:
            raise ValueError('format= needs destination=')
        if destination is None and row_factory is NamedList:
            return self._rows(sqlparams, bindings)
        compiled = self._statement(self.compiled, sqlparams, bindings)
        if destination is not None:
            return write_rows(destination, self._chunks(compiled, _DATA_BLOCK)[1], format)
        if (compiled.evaluateBagColumns or any(c.encrypted or c.computed for c in compiled.columns)
                or getattr(getattr(self, '_read_table', self.table), 'onFetch', None) is not None):
            rows = self.handleBagColumns(self._fetchall(compiled), compiled)
            # #BAGCOLS can add fields on later rows. Read the shared index
            # after expansion so missing leaves also occupy a tuple position.
            if row_factory is tuple:
                return [row.values() for row in rows]
            rows = [dict(row) for row in rows]
        else:
            rows = self._fetchall(compiled, tuple if row_factory is tuple else dict)
        if row_factory is tuple or row_factory is dict:
            return rows
        # Run user code outside driver locks and transaction error handling.
        return [row_factory(**row) for row in rows]

    def _fetchall(self, compiled, row_factory=NamedList):
        self.table.db
        cursor = self.db.execute(compiled)
        try:
            return cursor.fetchall() if row_factory is NamedList else cursor._fetchall_as(row_factory)
        finally:
            cursor.close()

    def handleBagColumns(self, rows, compiled):
        """Legacy handleBagColumns: a #BAG value becomes a Bag, #BAGCOLS spreads its leaves into columns."""
        if not compiled.evaluateBagColumns:
            return self._after_read(rows, compiled)
        for row in rows:
            for field, separateCols in compiled.evaluateBagColumns:
                value = read_bag_column(row[field])
                if separateCols:
                    for path, leaf in value.get_leaves():
                        row[f'{field}_{path.replace(".", "_")}'] = leaf
                    row[field] = None
                else:
                    row[field] = value
        return self._after_read(rows, compiled)

    def cursor(self, *, sqlparams=None, **bindings):
        """Execute the query and return its open cursor; the caller closes it."""
        return self.db.cursor(self._statement(self.compiled, sqlparams, bindings))

    def servercursor(self, *, sqlparams=None, **bindings):
        """A named server-side cursor on PostgreSQL; a normal cursor on SQLite (legacy gnrsqlite)."""
        return self._servercursor(self._statement(self.compiled, sqlparams, bindings))

    def _servercursor(self, compiled):
        return self.db.cursor(compiled, cursorname='asqueel_' + get_uuid())

    def serverfetch(self, arraysize=30, *, sqlparams=None, **bindings):
        """``(cursor, generator)``: the generator yields lists of at most ``arraysize`` rows."""
        return self._chunks(self._statement(self.compiled, sqlparams, bindings), arraysize)

    def _chunks(self, compiled, arraysize):
        cursor = self._servercursor(compiled)
        cursor.arraysize = arraysize
        return cursor, self._cursorGenerator(cursor)

    def iterfetch(self, arraysize=30, *, sqlparams=None, **bindings):
        """Yield the rows in lists of at most ``arraysize``, from a server-side cursor."""
        yield from self.serverfetch(arraysize, sqlparams=sqlparams, **bindings)[1]

    def _cursorGenerator(self, cursor):
        """Legacy _cursorGenerator: chunks until the cursor is exhausted, the last one empty."""
        try:
            rows = True
            while rows:
                rows = cursor.fetchmany()
                yield self.handleBagColumns(rows, self.compiled)
        finally:
            cursor.close()

    def _pkey_field(self, rows):
        """The row field that holds the primary key: ``pkey``, else the pkey column itself."""
        pkey = self.table.model.pkey
        if not rows:
            return pkey
        if 'pkey' in rows[0]:
            return 'pkey'
        if pkey in rows[0]:
            return pkey
        raise ValueError(f'The rows have no primary key: select ${pkey} or use addPkeyColumn=True')

    def fetchPkeys(self, *, sqlparams=None, **bindings):
        """The primary-key values of the rows, in query order."""
        rows = self._rows(sqlparams, bindings)
        pkey = self._pkey_field(rows)
        return [row[pkey] for row in rows]

    def fetchAsJson(self, key=None, *, sqlparams=None, **bindings):
        """The rows as a JSON array; datetimes in ISO format, other values through ``str``."""
        def default(value):
            return value.isoformat() if isinstance(value, datetime) else str(value)
        return json.dumps([dict(row) for row in self._rows(sqlparams, bindings)], default=default)

    def fetchAsDict(self, key=None, ordered=False, pkeyOnly=False, *, sqlparams=None, **bindings):
        """The rows keyed by ``key`` (default the pkey); ``pkeyOnly`` keeps only the pkey as value."""
        rows = self._rows(sqlparams, bindings)
        key = key or self._pkey_field(rows)
        factory = OrderedDict if ordered else dict
        if pkeyOnly:
            pkey = self._pkey_field(rows)
            return factory((row[key], row[pkey]) for row in rows)
        return factory((row[key], row) for row in rows)

    def fetchAsBag(self, key=None, *, sqlparams=None, **bindings):
        """A Bag with one node per row, labelled by ``key`` and sorted by it, the row as attributes."""
        rows = self._rows(sqlparams, bindings)
        key = key or self._pkey_field(rows)
        result = Bag()
        for row in sorted(rows, key=lambda row: row[key]):
            result.set_item(row[key], None, _attributes=dict(row))
        return result

    def fetchGrouped(self, key=None, asBag=False, ordered=False, *, sqlparams=None, **bindings):
        """Lists of rows grouped by ``key`` (default the pkey), in a dict, OrderedDict or Bag."""
        rows = self._rows(sqlparams, bindings)
        key = key or self._pkey_field(rows)
        result = Bag() if asBag else OrderedDict() if ordered else {}
        for row in rows:
            if row[key] in result:
                result[row[key]].append(row)
            else:
                result[row[key]] = [row]
        return result

    def fetchRecord(self, ignoreMissing=False, *, sqlparams=None, **bindings):
        """The single row of the query; with an explicit order_by, the first row.

        No row raises RecordNotFoundError, or returns None with ``ignoreMissing``;
        several rows raise RecordMultipleRowsError.
        """
        if self._options.get('order_by'):
            if self._compiled_first_row is None:
                options = dict(_copy(self._options), limit=1)
                self._compiled_first_row = self._compile(self.db.compiler.select, options)
            compiled = self._statement(self._compiled_first_row, sqlparams, bindings)
            rows = self.handleBagColumns(self._fetchall(compiled), compiled)
        else:
            rows = self._rows(sqlparams, bindings)
        if not rows:
            if ignoreMissing:
                return None
            raise RecordNotFoundError(f'No visible record in {self.table.fullname}')
        if len(rows) > 1:
            raise RecordMultipleRowsError(f'Multiple visible records in {self.table.fullname}')
        return rows[0]

    def sql_delete(self, *, ignore_partition=False, sqlparams=None, **bindings):
        """DELETE the rows this query selects, without triggers; returns the row count."""
        table = self.table.model
        plan = self._key_plan(table, sqlparams, bindings)
        compiled = self.db.write_compiler.delete_selection(table, plan, self.db.environment_snapshot(), ignore_partition=ignore_partition)
        return self._rowcount(compiled)

    def _rowcount(self, compiled):
        cursor = self.db.execute(compiled)
        rowcount: int = cursor.rowcount
        cursor.close()
        return rowcount

    def sql_update(self, values, *, ignore_partition=False, sqlparams=None, **bindings):
        """UPDATE the rows this query selects with ``values``, without triggers; returns the row count."""
        table = self.table.model
        plan = self._key_plan(table, sqlparams, bindings)
        compiled = self.db.write_compiler.update_selection(table, plan, values, self.db.environment_snapshot(), ignore_partition=ignore_partition)
        return self._rowcount(compiled)

    def delete(self, *, sqlparams=None, **bindings):
        """Delete the selected rows one by one through the write cycle; returns the rows."""
        table = self.table
        pkey = table.model.pkey
        rows = self._rows_to_write('delete', sqlparams, bindings)
        for row in rows:
            # A key string is reread: a row already removed by a cascade is skipped.
            table.delete(str(row[pkey]) if pkey in row else table.pkeyValue(row))
        return rows

    def update(self, updater, *, sqlparams=None, **bindings):
        """Update the selected rows one by one through the write cycle; returns their pkeys.

        ``updater`` is a dict merged into each row, or a callable changing the row in place.
        """
        table = self.table
        pkey = table.model.pkey
        pkeys = []
        for old_record in self._rows_to_write('update', sqlparams, bindings):
            record = _copy(old_record)
            if callable(updater):
                updater(record)
            else:
                record.update(updater)
            table.update(record, old_record=old_record)
            pkeys.append(record[pkey] if pkey in record else table.pkeyValue(record))
        return pkeys

    def _rows_to_write(self, terminal, sqlparams, bindings):
        """The selected rows with every physical column, locked, as dicts."""
        if self._source is not None:
            raise UnsupportedFeatureError('Composed queries are read-only')
        options = _copy(self._options)
        grouping = [name for name in (*_GROUPING, 'having') if options.get(name) is not None]
        if grouping:
            raise UnsupportedFeatureError(f'{", ".join(grouping)} is valid only in a SELECT, not in {terminal}')
        options['columns'] = ','.join(_reference(name) for name in self.table.model.columns)
        options['bagFields'] = True
        options['for_update'] = options.get('for_update') or True
        compiled = self._compile(self.db.compiler.select, options)
        compiled = self._statement(compiled, sqlparams, bindings)
        return [dict(row) for row in self.handleBagColumns(self._fetchall(compiled), compiled)]

    def _key_plan(self, table, sqlparams=None, bindings=None):
        """The query's SELECT with the same filters, order and limit, reduced to the key."""
        if self._source is not None:
            raise UnsupportedFeatureError('Composed queries are read-only')
        options = _copy(self._options)
        grouping = [name for name in (*_GROUPING, 'having') if options.get(name) is not None]
        if grouping:
            raise UnsupportedFeatureError(f'{", ".join(grouping)} is valid only in a SELECT, not in sql_update or sql_delete')
        options['columns'] = ','.join(_reference(name) for name in self.db.write_compiler.pkeys(table))
        options.pop('addPkeyColumn', None)
        options.pop('bagFields', None)
        plan = self._compile(self.db.compiler.plan_select, options)
        # Bind only the key SELECT. The write compiler merges the assignments
        # and prepares the whole statement afterwards, including driver names.
        allowed, missing = self.db.compiler.selection_parameters(plan)
        values = self._values(sqlparams, bindings, allowed)
        remaining = missing - values.keys()
        if remaining:
            raise ValueError('Missing query parameters: ' + ', '.join(sorted(remaining)))
        plan.params.update(values)
        return plan

    def selection(self, *args, **kwargs):
        raise UnsupportedFeatureError('selection(): Selection and Bag output are not available in this release')

    def describe(self, language='en'):
        """Describe the query through Rust without executing its SQL."""
        self.table.db
        self.db._check_open()
        if not isinstance(language, str):
            raise TypeError('Expected a language')
        if not hasattr(self.db.compiler, '_invoke'):
            raise UnsupportedFeatureError('Query descriptions require the Rust compiler')
        return self.db.compiler.compose_select(self, _copy(self._options), describe_language=language)

    def exists(self, *, sqlparams=None, **bindings):
        """Check for a row in the selected page, keeping its offset."""
        options = _copy(self._options)
        if options.get('limit') is None and self._source is None:
            options['limit'] = 1
        query = self._compile(self.db.compiler.select, options)
        cursor = self.db.execute(self._statement(query, sqlparams, bindings))
        try:
            return cursor.fetchone() is not None
        finally:
            cursor.close()

    def count(self, *, sqlparams=None, **bindings):
        """Reuse the count statement, never the number of matching rows."""
        self.table.db
        # A change in the environment can add or remove a partition predicate
        # or change a literal expanded by #ENV. Never reuse that old count.
        environment = self.db.environment_snapshot()
        if self._compiled_count is None or self._count_environment != environment:
            self._compiled_count = self._compile(self.db.compiler.count)
            self._count_environment = environment
        cursor = self.db.execute(self._statement(self._compiled_count, sqlparams, bindings))
        try:
            rows = cursor.fetchall()
            name = cursor.description[0][0]
        finally:
            cursor.close()
        # Legacy count returns rows for grouped/distinct queries.
        if len(rows) == 1 and name == 'gnr_row_count':
            return int(rows[0][0])
        return len(rows)


class SqlTable(CrudMixin, TriggersMixin, TableBehaviors, NumberingMixin, AttachmentMixin):
    """Database-bound application table with stable column/relation handles."""

    def __init__(self, tblobj, db):
        self.model = tblobj
        self.fullname = tblobj.fullname
        self._db = db

    @property
    def db(self):
        if self.model.db is None:
            raise UnsupportedFeatureError('Table is not bound to a database: reloadModel replaced its model')
        return self._db

    def __getattr__(self, name):
        """Read missing members from the model, preserving their original binding."""
        # Bypass this fallback if model is not yet installed (e.g. during construction).
        model = object.__getattribute__(self, 'model')
        try:
            return getattr(model, name)
        except AttributeError:
            raise AttributeError(f'{model.fullname}: no attribute {name!r}') from None

    def column(self, name):
        return self.model.column(name)

    def sql_formula___protecting_reasons(self, attr):
        """Legacy sysFields formula; this describes reasons, not write checks."""
        attributes = self.model.attributes
        protection = attributes.get('protectionColumn')
        return self._sql_reasons('__protected_by_', protection)

    def sql_formula___invalid_reasons(self, attr):
        """Legacy sysFields formula, including NULL when no rules are declared."""
        return self._sql_reasons('__invalid_by_')

    def _sql_reasons(self, prefix, protection=None):
        def reason(name, condition, label):
            literal = "'" + label.replace("'", "''") + "'"
            reference = '$' + name
            return f'CASE WHEN {reference} {condition} THEN {literal} ELSE NULL END'

        reasons = [reason(protection, 'IS NOT NULL', protection)] if protection else []
        columns = self.model.virtual_columns.items()
        reasons.extend(reason(name, 'IS TRUE', name[len(prefix):])
                       for name, column in columns if name.startswith(prefix))
        return self.db.adapter.string_join(reasons, ',') if reasons else 'NULL'

    readColumns = refused_property('readColumns')
    countRecords = refused_property('countRecords')
    recordAs = refused_property('recordAs')
    cachedRecord = refused_property('cachedRecord')
    sqlWhereFromBag = refused_property('sqlWhereFromBag')
    whereTranslator = refused_property('whereTranslator')

    def _structured_where(self, filters):
        """Bind literal values once, before the query is copied for count or writes."""
        if not filters:
            raise ValueError('An empty filter mapping would select every row')
        conditions, params = [], {}
        for index, (name, value) in enumerate(filters.items()):
            if not isinstance(name, str):
                raise ValueError('Filter keys must be column names')
            field = name if name.startswith(('$', '@')) else _reference(name)
            column = self.column(field)
            if column is None or column.tag != 'column':
                raise ValueError(f'Expected a physical filter column: {name}')
            if value is None:
                conditions.append(f'{field} IS NULL')
                continue
            mode = column.encrypted
            if mode in ('R', 'X'):
                raise ValueError(f'Cannot compare encrypted column {name} in mode {mode}')
            many = isinstance(value, (list, tuple))
            if mode == 'Q':
                encrypt = self.db.encryptor.encrypt
                value = [encrypt(item, 'Q') for item in value] if many else encrypt(value, 'Q')
            elif isinstance(value, bytes) or (isinstance(value, str) and value.startswith(('$', '@'))):
                # Legacy scalar bindings can be interpreted as field references.
                value, many = [value], True
            parameter = f'__filter_{index}'
            params[parameter] = value
            operator = 'IN' if many else '='
            conditions.append(f'{field} {operator} :{parameter}')
        return ' AND '.join(conditions), params

    def embeddingJobs(self, field, *, limit=100, after=None):
        """Read a bounded batch of pending work for the application scheduler."""
        from .embeddings import pending
        return pending(self, field, limit, after)

    def storeEmbedding(self, job, vector):
        """Store a result only if this job is still current, without committing."""
        from .embeddings import store
        return store(self, job, vector)

    def vectorQuery(self, field, vector, *, columns=None, condition=None, limit=10, **kwargs):
        """Nearest current embeddings by cosine distance, with ordinary table filters."""
        from .embeddings import nearest
        return nearest(self, field, vector, columns, condition, limit, kwargs)

    def hybridQuery(self, querystring, *, field, vector=None, mode='fusion', columns=None,
                    condition=None, language=None, limit=10, candidates=None, **kwargs):
        """Fuse local text and vector results, or rerank only text matches."""
        from .embeddings import hybrid
        return hybrid(self, querystring, field, vector, mode, columns, condition,
                      language, limit, candidates, kwargs)

    def tsQuery(self, querystring=None, language=None, columns=None, condition=None,
                rank=True, snippet=True, *, field=None, **kwargs):
        """Search a local fullText field or the shared document catalog."""
        from .fulltext import identifier
        catalog = self.model.attributes.get('fts_catalog')
        if catalog:
            if field is not None:
                raise ValueError('field is only used for local search')
            vector, text = 'document_tsv', 'document_text'
            columns = columns or '$name'
            language = language or catalog
        else:
            fields = self.model.attributes.get('fts_local', {})
            if field is None and len(fields) == 1:
                field = next(iter(fields))
            if field not in fields:
                raise ValueError('Select a declared local fullText field')
            vector, text = identifier(field) + '_tsv', field
            columns = columns or '$' + field
            language = language or fields[field]
        if not isinstance(columns, str):
            columns = ', '.join(columns)
        where = f'#TSQUERY(${vector}, :fts_term, :fts_language)'
        if catalog:
            where += ' AND $document_language = :fts_language'
        if condition:
            where += f' AND ({condition})'
        if rank:
            columns += ', #TSRANK AS rank'
            tie_breaker = f', ${self.model.pkey}' if self.model.pkey else ''
            kwargs.setdefault('order_by', '#TSRANK DESC' + tie_breaker)
        if snippet:
            columns += ', $document_snippet' if catalog else f', #TSHEADLINE(${text}) AS snippet'
        return self.query(columns=columns, where=where, fts_term=querystring,
                          fts_language=language, **kwargs)

    def query(self, columns='*', where=None, sqlparams=None, **options_or_bindings):
        self.db._check_open()
        if columns is None or columns == '':
            raise not_available(f'columns={columns!r}')
        incoming = dict(options_or_bindings)
        for alias, native in _ALIASES.items():
            if alias in incoming:
                if native in incoming:
                    raise ValueError(f'Conflicting query options: {alias} and {native}')
                incoming[native] = incoming.pop(alias)
        select_options = _SELECT_OPTIONS
        unsupported_options = _UNSUPPORTED
        select_options = select_options | {'addPkeyColumn'}
        unsupported_options = unsupported_options - {'addPkeyColumn'}
        join_conditions = sorted(key for key in incoming if key.startswith('jc_'))
        if join_conditions:
            raise not_available(f'join condition keyword {join_conditions[0]}')
        unsupported = incoming.keys() & unsupported_options
        if unsupported:
            name = sorted(unsupported)[0]
            raise UnsupportedFeatureError(f'query option {name!r} is not available in this release')
        filter_params = None
        if isinstance(where, Mapping):
            where, filter_params = self._structured_where(where)
        options = {'columns': columns, 'where': where}
        options.update({key: incoming.pop(key) for key in list(incoming) if key in select_options})
        groups = [k for k in _GROUPING if options.get(k) is not None]
        if len(groups) > 1:
            raise ValueError('Use only one of group_by, rollup, cube and grouping_sets')
        if options.get('for_update') and (options.get('distinct') or groups):
            raise UnsupportedFeatureError('for_update is incompatible with distinct or group_by, rollup, cube or grouping_sets')
        bindings = _bindings(sqlparams, incoming, filter_params)
        return SqlQuery(self, options, bindings, keyword_bindings=incoming)

    def cached(self, destinationName):
        """The cached fetch ``'owner:name'`` created from this table, to read by pages."""
        return cached_fetch.CachedFetch(self, destinationName)

    def _key_selector(self, pkey):
        names = self.model.physical_columns(self.model.pkey) if self.model.pkey else ()
        if not names:
            raise ValueError(f'{self.fullname} has no declared primary key')
        values = self.db.write_compiler.key_values(self.model, pkey)
        if any(value is None for value in values):
            raise ValueError('Primary-key values must not be None')
        bindings = {}
        conditions = []
        for index, (name, value) in enumerate(zip(names, values)):
            parameter = f'__record_key_{index}'
            bindings[parameter] = _copy(value)
            conditions.append(f'{_reference(name)} = :{parameter}')
        return ' AND '.join(conditions), bindings

    def record(self, pkey, *, ignoreMissing=False, virtual_columns=None,
               sqlContextName=None, _storename=None, storename=None, authorize=None,
               joinConditions=None):
        """Prepare a GenroPy single-record read with lazy model relations.

        Authorize the key before reading. Single records bypass the query's
        partition, draft and logical deletion filters.
        """
        from .record_bag import SqlRecord
        if _storename is not None and storename is not None:
            raise ValueError('Specify only one of _storename and storename')
        store = _storename if _storename is not None else storename
        if store is None:
            store = self.model.pkg.attributes.get('storename')
        return SqlRecord(self, pkey, ignoreMissing, virtual_columns, sqlContextName,
                         store, authorize, _copy(joinConditions or {}))

    @property
    def currentTrigger(self):
        """Current write operation; ``parent`` is the operation that caused it."""
        return getattr(self.db, 'currentTrigger', None)

    def sql_insert(self, record, adapt=None, format=None, *, ignore_partition=False):
        """Insert without triggers (legacy raw_insert); a list runs one executemany per column set.

        Missing keys are assigned first (checkPkey); in a list each further
        integer key is the next integer. A key the database generates is left out.

        ``record`` can also be an open CSV, JSON or TYTX text file (``format``
        or the extension of its name): it is read and inserted in blocks and
        the row count is returned. ``adapt`` passes every record through
        :meth:`adaptRecord`; by default it is on for a file and off for a
        record or a list.
        """
        if hasattr(record, 'read'):
            return self._sql_insert_file(record, True if adapt is None else adapt, format, ignore_partition)
        if format is not None:
            raise ValueError('format= is for a file; a record or a list has no format')
        if adapt:
            record = ([self._adapted(item, index) for index, item in enumerate(record, 1)]
                      if isinstance(record, list) else self._adapted(record, 1))
        writer, snapshot = self.db.write_compiler, self.db.environment_snapshot()
        self._assign_keys(record if isinstance(record, list) else [record])
        if isinstance(record, list):
            for compiled, params in writer.insert_many(self.model, record, snapshot, ignore_partition=ignore_partition):
                self.db.executemany(compiled, params).close()
            return record
        cursor = self.db.execute(writer.insert(self.model, record, snapshot, ignore_partition=ignore_partition))
        rows = cursor.fetchall() if cursor.description is not None else []
        cursor.close()
        if rows:
            record.update(dict(rows[0]))
        return record

    def _sql_insert_file(self, stream, adapt, format, ignore_partition=False):
        count, block = 0, []
        for count, record in enumerate(read_records(stream, format), 1):
            block.append(self._adapted(record, count) if adapt else record)
            if len(block) == _DATA_BLOCK:
                self.sql_insert(block, ignore_partition=ignore_partition)
                block = []
        if block:
            self.sql_insert(block, ignore_partition=ignore_partition)
        return count

    def _adapted(self, record, index):
        try:
            return self.adaptRecord(record)
        except ValueError as error:
            raise ValueError(f'{self.fullname} record {index}: {error}') from error

    def adaptRecord(self, record):
        """Convert the text values of ``record`` to the dtype of their column and return it.

        Generic conversion for untyped sources such as CSV and JSON; a table
        class can override it. Values that already have a type are left as
        they are. A key that is not a column, or a text that does not convert,
        raises ``ValueError``.
        """
        columns = self.model.columns
        for key, value in record.items():
            column = columns.get(key)
            if column is None:
                raise ValueError(f'{key!r} is not a column of {self.fullname}')
            if isinstance(value, str):
                record[key] = _adapt_text(key, value, column.dtype)
        return record

    def _assign_keys(self, records):
        pkey = self.model.pkey
        if not pkey:
            return
        if self._pkey_from_database():
            return
        column = self.model.columns.get(pkey)
        integer = column is not None and column.dtype in _INTEGER_DTYPES
        next_integer = None
        for record in records:
            if integer and next_integer is not None and record.get(pkey) in (None, ''):
                record[pkey] = next_integer
            else:
                self.checkPkey(record)
            if integer and record.get(pkey) is not None:
                next_integer = max(next_integer or 0, record[pkey] + 1)

    def sql_update(self, record, old_record=None, pkey=None, *, ignore_partition=False):
        """Update without triggers (legacy raw_update); the key comes from old_record, pkey or record."""
        self.db.execute(self.db.write_compiler.update(
            self.model, record, self.db.environment_snapshot(), pkey=pkey, old_record=old_record, ignore_partition=ignore_partition)).close()

    def sql_delete(self, record, *, ignore_partition=False):
        """Delete without triggers or related actions (legacy raw_delete)."""
        self.db.execute(self.db.write_compiler.delete(self.model, record, self.db.environment_snapshot(), ignore_partition=ignore_partition)).close()


def _finish_rows(table, rows, plan):
    """Finish a SQL batch before exposing it to callers or export formats."""
    if plan:
        methods = []
        for step in plan['steps']:
            method = getattr(table, step['method'], None)
            if not callable(method):
                raise ValueError(f"Missing computedColumn method {table.fullname}.{step['method']}")
            methods.append((step, method))
        internal = set(plan['hidden'])
        internal.update(step['field'] for step, _ in methods if step['field'] not in step['outputs'])
        clean = []
        for raw in rows:
            row = dict(raw)
            for step, method in methods:
                field = step['field']
                value = method(row, field=field)
                row[field] = value
                for alias in step['outputs']:
                    row[alias] = value
            public = {key: value for key, value in row.items() if key not in internal}
            clean.append(NamedList({key: i for i, key in enumerate(public)}, list(public.values())))
        rows = clean
    hook = getattr(table, 'onFetch', None)
    if rows and hook is not None:
        hook(rows)
    return rows
