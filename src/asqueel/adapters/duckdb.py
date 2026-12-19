"""Embedded DuckDB backend. A session uses one transaction on one driver connection."""
from __future__ import annotations

from collections import deque
import re
from weakref import ref

from .._sql_parameters import substitute_parameters
from ..contracts import UnsupportedFeatureError
from .base import SqlDbAdapter as SqlDbBaseAdapter, sql_literal


class _Connection:
    def __init__(self, native):
        self.native = native
        self.active = False
        self._result = None

    @property
    def result(self):
        return self._result() if self._result is not None else None

    @result.setter
    def result(self, cursor):
        # The driver may drop abandoned results when nobody can fetch from them.
        self._result = ref(cursor) if cursor is not None else None

    def cursor(self):
        return _Cursor(self)

    def begin(self):
        if self.result is not None:
            self.result.detach()
        if not self.active:
            self.native.begin()
            self.active = True

    def commit(self):
        if self.active:
            if self.result is not None:
                self.result.detach()
            self.native.commit()
            self.active = False

    def rollback(self):
        if self.active:
            if self.result is not None:
                self.result.close()
            self.native.rollback()
            self.active = False

    def close(self):
        if self.result is not None:
            self.result.close()
        self.native.close()


class _Cursor:
    """DuckDB.cursor() opens another transaction. Read from the session's handle.

    DuckDB replaces its result on the next execution. Only buffer unread rows
    when a second statement needs that handle while its predecessor is open.
    """

    def __init__(self, connection):
        self.connection = connection
        self.description = None
        self.rowcount = -1
        self.arraysize = 1
        self.buffer = deque()
        self.closed = False

    def execute(self, sql, params=None):
        self._check_open()
        self.buffer.clear()
        conn = self.connection
        if conn.result is self:
            conn.result = None
        conn.begin()
        statements = conn.native.extract_statements(sql)
        # Row policies track environment keys even when they emitted no predicate.
        # DuckDB rejects any binding not consumed by the statement.
        names = set().union(*(statement.named_parameters for statement in statements))
        bindings = {key: value for key, value in (params or {}).items() if key in names}
        conn.native.execute(sql, bindings)
        self.description = conn.native.description
        self.rowcount = -1
        conn.result = self
        if self.description and [column[0] for column in self.description] == ['Count']:
            # DuckDB returns an internal Count for statements without RETURNING.
            statement = statements[-1]
            if statement.type.name in ('INSERT', 'UPDATE', 'DELETE', 'MERGE_INTO', 'COPY', 'CREATE', 'DROP', 'ALTER'):
                import duckdb
                # tokenize() returns UTF-8 byte offsets, including after non-ASCII text.
                encoded = statement.query.encode()
                if not any(token == duckdb.token_type.keyword and encoded[pos:pos + 9].upper() == b'RETURNING'
                           for pos, token in duckdb.tokenize(statement.query)):
                    row = self.fetchone()
                    self.rowcount = row[0] if row is not None else -1
                    self.description = None
                    conn.result = None
        return self

    def executemany(self, sql, params_seq):
        self._check_open()
        self.buffer.clear()
        conn = self.connection
        if conn.result is self:
            conn.result = None
        conn.begin()
        conn.native.executemany(sql, params_seq)
        self.description = None
        self.rowcount = -1
        return self

    def detach(self):
        self.buffer.extend(self.connection.native.fetchall())
        self.connection.result = None

    def close(self):
        if self.connection.result is self:
            self.connection.result = None
        self.closed = True
        self.buffer.clear()

    def _check_open(self):
        if self.closed:
            raise ValueError('DuckDB cursor is closed')

    def fetchone(self):
        self._check_open()
        if self.connection.result is self:
            return self.connection.native.fetchone()
        return self.buffer.popleft() if self.buffer else None

    def fetchmany(self, size=None):
        self._check_open()
        size = self.arraysize if size is None else size
        if self.connection.result is self:
            return self.connection.native.fetchmany(size)
        return [self.buffer.popleft() for _ in range(min(size, len(self.buffer)))]

    def fetchall(self):
        self._check_open()
        if self.connection.result is self:
            self.connection.result = None
            return self.connection.native.fetchall()
        rows = list(self.buffer)
        self.buffer.clear()
        return rows


class SqlDbAdapter(SqlDbBaseAdapter):
    dialect = 'duckdb'
    binding = 'duckdb_named'
    exists_derived_suffix = ''
    capabilities = frozenset({
        'select', 'insert', 'update', 'delete', 'returning_insert',
        'returning_update', 'returning_delete', 'default_values', 'left_join', 'limit', 'offset',
    })
    # DuckDB foreign keys have no ON UPDATE action.
    on_update_sql_default = None

    def exists_literal(self, value: bool) -> str:
        return 'TRUE' if value else 'FALSE'

    def connect(self, conninfo='', *, dbname=None, **options):
        import duckdb
        if conninfo and dbname:
            raise ValueError('Supply a DuckDB filename once')
        name = dbname or conninfo
        if not name:
            raise ValueError('DuckDB requires a database filename or :memory:')
        if options:
            raise ValueError(f'Unsupported DuckDB options: {sorted(options)}')
        return _Connection(duckdb.connect(name))

    def parameter_name(self, name):
        # DuckDB folds names to lowercase. Escape mixed-case names and the
        # escape prefix itself, retaining ordinary readable parameter names.
        if name.isascii() and name.islower() and not name.startswith('__asq_'):
            return name
        return '__asq_' + name.encode().hex()

    def prepareSqlText(self, sql, kwargs):
        if re.match(r'\s*LOCK\b', sql, re.I):
            raise UnsupportedFeatureError('DuckDB does not support table locks')
        used = {}

        def bind(match):
            key = match['parameter']
            value = kwargs[key]
            # DuckDB lists use Python membership semantics, including NULL.
            # A subquery preserves SQL IN / NOT IN's three-valued logic.
            name = self.parameter_name(key)
            token = '$' + name
            if re.search(r'\bIN\s*$', sql[:match.start()], re.I):
                token = f'(SELECT unnest({token}))'
            used[name] = list(value) if isinstance(value, set) else value
            return token

        return substitute_parameters(sql, bind, self.dialect), used

    def setConstraintsDeferred(self):
        raise UnsupportedFeatureError('DuckDB does not support deferred constraints')

    def vacuum(self, table='', full=False):
        raise UnsupportedFeatureError('DuckDB does not support the Asqueel vacuum operation')

    def string_join(self, expressions, separator):
        if not expressions:
            return "''"
        return f"concat_ws({sql_literal(separator)}, {', '.join(expressions)})"

    def join_sql_subquery(self, sql, alias):
        # string_agg requires a constant separator. Prefix each value with
        # its own separator, then remove just the first prefix.
        row = self.adaptSqlName(alias)
        return (f"(SELECT coalesce(substr(string_agg(concat({row}.separator, {row}.value), ''), "
                f"1 + length(coalesce(first({row}.separator), ''))), '') FROM ({sql}) AS {row} "
                f'WHERE {row}.value IS NOT NULL)')

    def picked_value(self, test, value):
        return f'first({value}) FILTER (WHERE {test})'

    def collection_json(self, fields, position, windows):
        order = f' ORDER BY {position}' if position else ''
        return f'to_json(list(json_object({self.json_arguments(fields)}){order}))'

    def json_sql_subquery(self, sql, alias, columns):
        row = self.adaptSqlName(alias)
        return f"(SELECT coalesce(to_json(list({row})), '[]') FROM ({sql}) AS {row})"

    def xml_sql_subquery(self, sql, alias, columns):
        raise UnsupportedFeatureError('DuckDB does not support to_xml (Bag XML)')

    def aggregate_sql_subquery(self, sql, mode, alias, columns):
        if mode == 'json':
            row = self.adaptSqlName(alias)
            return f'(SELECT to_json(list({row})) FROM ({sql}) AS {row})'
        raise UnsupportedFeatureError(f'DuckDB does not support subQueryColumn mode={mode!r}')

    def bag_item_formula(self, bagcolumn, dtype):
        raise UnsupportedFeatureError('DuckDB does not support bagItemColumn XPath extraction')
