"""SQLite adapter on the stdlib driver, after legacy ``gnrsqlite``.

Attached schemas and connection-level write locking.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time
from decimal import Decimal
import os
from pathlib import Path
import re
import sqlite3

from .._legacy_sql import split_sql
from ..contracts import UnsupportedFeatureError
from .base import SqlDbAdapter as SqlDbBaseAdapter, mask_bounds, sql_literal


_ILIKE = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\]"
    r"|--[^\r\n]*|/\*[\s\S]*?\*/|(?<![\w:$@])(?P<operator>ILIKE)(?![\w$])",
    re.I,
)


class SqlDbAdapter(SqlDbBaseAdapter):
    """Common SELECT/DML syntax; SQLite-specific RETURNING and pagination."""

    dialect = 'sqlite'
    binding = 'sqlite_named'
    # Prevent flattening without imposing a maximum number of rows.
    exists_derived_suffix = ' LIMIT -1 OFFSET 0'
    capabilities = frozenset({
        'select', 'insert', 'update', 'delete', 'returning_insert',
        'returning_update', 'returning_delete', 'left_join', 'limit', 'offset',
        'default_values', 'for_update', 'cached_fetch',
    })

    def connect(self, conninfo='', *, dbname=None, schemas=(), foreignKeys=True, **kwargs):
        if sqlite3.sqlite_version_info < (3, 35, 0):
            raise RuntimeError('SQLite 3.35 or later is required for RETURNING')
        if conninfo and dbname:
            raise ValueError('Supply a SQLite filename once')
        name = dbname or conninfo
        if not name:
            raise ValueError('SQLite requires a database filename or :memory:')
        allowed = {'timeout', 'cached_statements'}
        if set(kwargs) - allowed:
            raise ValueError(f'Unsupported SQLite options: {sorted(set(kwargs) - allowed)}')
        kwargs.setdefault('timeout', 20.0)
        self._register_converters()
        if name != ':memory:' and not os.path.exists(name):
            # Legacy gnrsqlite.connect creates the folder of a missing database file.
            os.makedirs(os.path.dirname(os.path.abspath(name)), exist_ok=True)
        # The driver's own legacy transaction control, as gnrsqlite: a deferred
        # BEGIN before the first INSERT/UPDATE/DELETE; reads open no transaction.
        connection = sqlite3.connect(name, isolation_level='DEFERRED', check_same_thread=False,
                                     detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES, **kwargs)
        try:
            # gnrsqlite registers this function for its ~* -> REGEXP translation.
            connection.create_function('regexp', 2, self._regexp)
            connection.execute(f"PRAGMA foreign_keys = {'ON' if foreignKeys else 'OFF'}")
            for schema in schemas:
                if schema == 'main':
                    continue
                if not isinstance(schema, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', schema) or schema == 'temp':
                    raise ValueError('SQLite attached schema names must be simple identifiers other than temp')
                # Legacy gnrsqlite._attach; same layout as SqliteDatabase.schema_files() of asqueel-migration 0.3.
                path = ':memory:' if name == ':memory:' else str(Path(name).with_name(f'{schema}.db'))
                connection.execute(f'ATTACH DATABASE ? AS "{schema}"', (path,))
        except BaseException:
            connection.close()
            raise
        return connection

    @staticmethod
    def _register_converters():
        """Legacy gnrsqlite converters, keyed by the declared types of the migration DDL.

        The sqlite3 registry is process-wide, as in the legacy.
        """
        # Only the date part, also when a datetime string reached a date column.
        sqlite3.register_converter('date', lambda value: date.fromisoformat(value.decode()[:10]))
        sqlite3.register_converter('time', lambda value: time.fromisoformat(value.decode()))
        sqlite3.register_converter('timestamp', lambda value: datetime.fromisoformat(value.decode()))
        sqlite3.register_converter('numeric', lambda value: Decimal(value.decode()))
        for name in ('boolean', 'bool'):
            sqlite3.register_converter(name, lambda value: bool(int(value)))

    @staticmethod
    def _regexp(expression, item):
        return re.compile(expression, re.U).match(item) is not None

    def setConstraintsDeferred(self):
        """The foreign keys of the current transaction are checked at commit."""
        self.dbroot.execute('PRAGMA defer_foreign_keys = ON').close()

    def vacuum(self, table='', full=False):
        """``VACUUM`` on ``main`` and on every attached schema, then ``ANALYZE [table]``.

        Runs on a separate connection to the same files. ``VACUUM`` always
        rebuilds the file on SQLite, so ``full`` adds nothing.
        """
        conninfo, connect_kwargs = self.dbroot._connection_settings()
        with closing(self.connect(conninfo, **connect_kwargs)) as connection:
            connection.execute('VACUUM')
            for schema in connect_kwargs.get('schemas', ()):
                if schema != 'main':
                    connection.execute(f'VACUUM "{schema}"')
            connection.execute(f'ANALYZE {table}'.rstrip())

    def _begin(self, connection, query):
        """A locked query takes the write reservation; the driver begins the others."""
        if not query.for_update:
            return
        if not connection.in_transaction:
            connection.execute('BEGIN IMMEDIATE')
            return
        if not query.lock_table or not query.lock_column:
            raise ValueError('A locked SQLite query requires a physical table and column')
        # Acquire the write reservation without changing rows or ending the transaction.
        connection.execute(f'UPDATE {query.lock_table} SET {query.lock_column}={query.lock_column} WHERE 0')

    def install_row_maker(self, cursor, make_row) -> bool:
        if not isinstance(cursor, sqlite3.Cursor):
            return False
        cursor.row_factory = None if make_row is tuple else lambda _, values: make_row(values)
        return True

    def execute(self, connection, query, cursorname=None):
        """SQLite has no server-side cursors: ``cursorname`` is ignored, as legacy."""
        self.validate(query)
        self._begin(connection, query)
        return super().execute(connection, query)

    def executemany(self, connection, query, params_seq):
        """One statement, one parameter mapping per execution; no result rows."""
        self.validate(query)
        self._begin(connection, query)
        return super().executemany(connection, query, params_seq)

    def _params(self, params):
        return {name: self._value(value) for name, value in params.items()}

    @staticmethod
    def _value(value):
        if isinstance(value, (date, datetime, time)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        return value

    def prepareSqlText(self, sql, kwargs):
        """Legacy gnrsqlite: ILIKE as LIKE, ``~*`` as REGEXP, IS TRUE/FALSE on 0/1."""
        sql = self.adaptTupleListSet(sql, kwargs)
        # Adapt only the ILIKE token, keeping quoted SQL and bindings intact.
        sql = _ILIKE.sub(lambda match: match['operator'][1:] if match['operator'] else match[0], sql)
        sql = sql.replace('~*', ' REGEXP ')
        sql = re.sub(r'(\(*)(["\w]["\w.]*) +IS +(NOT +)?(TRUE|FALSE)',
                     self._booleanSubCb, sql, flags=re.I)
        return sql, kwargs

    def _booleanSubCb(self, match):
        """gnrsqlite._booleanSubCb."""
        prefix, expr, is_not, truth = match.groups()
        value = '1' if truth.upper() == 'TRUE' else '0'
        if is_not:
            return '%s(%s IS NULL OR %s !=%s)' % (prefix, expr, expr, value)
        return '%s(%s IS NOT NULL AND %s =%s)' % (prefix, expr, expr, value)

    def bag_item_formula(self, bagcolumn, dtype):
        raise UnsupportedFeatureError('SQLite does not support legacy bagItemColumn XPath extraction')

    def join_sql_subquery(self, sql, alias):
        """Concatenate an ordered row source, preserving empty-value positions."""
        row = self.adaptSqlName(alias)
        return (f"(SELECT COALESCE(group_concat({row}.value, {row}.separator), '') "
                f'FROM ({sql}) AS {row})')

    def extract_part(self, part, field):
        fmt = dict(YEAR='%Y', MONTH='%m', DAY='%d', HOUR='%H', MINUTE='%M', SECOND='%S')[part]
        return f"CAST(strftime('{fmt}', {field}) AS INTEGER)"

    def collection_json(self, fields, position, windows):
        aggregate = f'json_group_array(json_object({self.json_arguments(fields)}))'
        if not position:
            return aggregate
        # Aggregate ORDER BY requires SQLite 3.44. A full window also
        # preserves JSON object values on supported versions from 3.35.
        name = self.adaptSqlName(f'__asq_json_{len(windows)}')
        windows[name] = (aggregate, position)
        return f'MAX({name})'

    def json_sql_subquery(self, sql, alias, columns):
        """Build JSON objects from the query's selected names and native values."""
        row = self.adaptSqlName(alias)
        fields = []
        for column in split_sql(columns):
            # The legacy may omit result metadata for authored aliases. Read
            # the actual projection instead: SQLite keeps an unquoted alias's
            # case and names an unaliased expression after its SQL text.
            parts = split_sql(column, ' AS ')
            name = parts[-1].strip()
            if len(parts) == 2 and name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('""', '"')
            fields.extend(["'" + name.replace("'", "''") + "'", row + '.' + self.adaptSqlName(name)])
        return f'(SELECT json_group_array(json_object({", ".join(fields)})) FROM ({sql}) AS {row})'

    def xml_sql_subquery(self, sql, alias, columns):
        raise UnsupportedFeatureError('SQLite does not support to_xml (Bag XML)')

    def aggregate_sql_subquery(self, sql, mode, alias, columns):
        raise UnsupportedFeatureError(f'SQLite does not support legacy subQueryColumn mode={mode!r}')

    def string_join(self, expressions, separator):
        # Prefix each non-NULL term, then remove exactly the first separator.
        # Unlike trim(), this preserves separator characters in the values.
        literal = "'" + separator.replace("'", "''") + "'"
        terms = [f"COALESCE({literal} || ({expression}), '')" for expression in expressions]
        joined = ' || '.join(terms) or "''"
        return f'substr({joined}, {len(separator) + 1})'

    def concat_template(self, parts):
        # concat() needs SQLite 3.44; COALESCE keeps the same NULL rule on 3.35.
        terms = [f"'{text.replace(chr(39), chr(39) * 2)}'" if literal
                 else f"COALESCE(CAST(({text}) AS TEXT), '')" for text, literal in parts]
        return f"({' || '.join(terms) or chr(39) * 2})"

    def collection_join(self, source, rows, outer, alias, owner, projected, target, windows):
        """Without LATERAL, rank by owner before grouping the retained rows."""
        table, parent, keys = owner()
        if not keys:
            raise UnsupportedFeatureError('SQLite limited aggregation requires an owner primary key')
        q = self.adaptSqlName
        inner = projected or source
        inner.joins.append(f'JOIN {table} AS {q(parent)} ON 1=1')
        used = {c.sqlname.casefold() for c in target.columns.values()}
        used.update(c.name.casefold() for c in inner.result_columns)

        def private(name):
            while name.casefold() in used:
                name += '_'
            return q(name)

        partitions, groups, tests = [], [], []
        for i, key in enumerate(keys):
            name = private(f'__asq_owner_{i}')
            inner.columns += f', {key} AS {name}'
            if inner.group_by:
                inner.group_by += ', ' + key
            part = key
            if projected:
                part = f'{q(source.maintable_as)}.{name}'
                source.columns += f', {part} AS {name}'
            partitions.append(part)
            group = f'{q(outer.maintable_as)}.{name}'
            rows.columns += f', {group} AS {name}'
            outer.columns += f', {group} AS {name}'
            groups.append(group)
            tests.append(f'{alias}.{name} = {key}')
        if projected:
            source.maintable = f'({inner.get_sqltext(self)})'
            on = ' AND '.join(f'{part} = {key}' for part, key in zip(partitions, keys, strict=True))
            source.joins.append(f'JOIN {table} AS {q(parent)} ON {on}')
        if source.limit:
            rank = private('__asq_rank')
            source.columns += (f', ROW_NUMBER() OVER (PARTITION BY {", ".join(partitions)} '
                               f'ORDER BY {source.order_by}) AS {rank}')
            rows.where = f'{q(rows.maintable_as)}.{rank} <= {source.limit}'
            source.order_by, source.limit = '', None
        partition = f'PARTITION BY {", ".join(groups)} '
        rows.columns = rows.columns.replace('\x00partition\x00', partition)
        if q(parent) + '.' in rows.columns:
            on = ' AND '.join(f'{part} = {key}' for part, key in zip(groups, keys, strict=True))
            rows.joins.append(f'JOIN {table} AS {q(parent)} ON {on}')
        rows.maintable = f'({source.get_sqltext(self)})'
        outer.maintable = f'({rows.get_sqltext(self)})'
        if windows:
            columns = [f'{q(rows.maintable_as)}.*']
            for name, (aggregate, position) in windows.items():
                columns.append(f'{aggregate} OVER ({partition}ORDER BY {position} '
                               f'ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS {name}')
            outer.maintable = (f'(SELECT {", ".join(columns)} FROM {outer.maintable} '
                               f'AS {q(rows.maintable_as)})')
        outer.group_by = ', '.join(groups)
        return f'LEFT JOIN ({outer.get_sqltext(self)}) AS {alias} ON ' + ' AND '.join(tests)

    def query_choice_join(self, source, outer, alias, owner):
        """Rank the projected groups once per owner, retaining native SQLite types."""
        table, parent, keys = owner()
        if not keys:
            raise UnsupportedFeatureError('SQLite query selection requires an owner primary key')
        q = self.adaptSqlName
        source.joins.append(f'JOIN {table} AS {q(parent)} ON 1=1')
        partitions, tests = [], []
        names = {field.name.casefold() for field in source.result_columns}

        def private(name):
            while name.casefold() in names:
                name += '_'
            return q(name)

        for index, key in enumerate(keys):
            name = private(f'__asq_owner_{index}')
            source.columns += f', {key} AS {name}'
            if source.group_by:
                source.group_by += ', ' + key
            partitions.append(f'{q(outer.maintable_as)}.{name}')
            tests.append(f'{alias}.{name} = {key}')
        if q(parent) + '.' in outer.where:
            # A post-group condition can bind another field of the owner.
            # The ranking SELECT is a separate scope from the grouped SELECT.
            on = ' AND '.join(f'{part} = {key}' for part, key in zip(partitions, keys, strict=True))
            outer.joins.append(f'JOIN {table} AS {q(parent)} ON {on}')
        rank = private('__asq_rank')
        outer.columns += ', ' + ', '.join(partitions)
        outer.columns += (f', ROW_NUMBER() OVER (PARTITION BY {", ".join(partitions)} '
                          f'ORDER BY {outer.order_by}) AS {rank}')
        outer.order_by, outer.limit = '', None
        outer.maintable = f'({source.get_sqltext(self)})'
        tests.append(f'{alias}.{rank} = 1')
        return f'LEFT JOIN ({outer.get_sqltext(self)}) AS {alias} ON ' + ' AND '.join(tests)

    def choice_join(self, plan, alias, keys, *, physical_table=None):
        # SQLite has no LATERAL. Compare the entire key to one correlated row.
        base = self.adaptSqlName(plan.maintable_as)
        plan.columns = ", ".join(f"{base}.{key}" for key in keys)
        match = ", ".join(f"{alias}.{key}" for key in keys)
        return f"LEFT JOIN {physical_table or plan.maintable} AS {alias} ON ({match}) = ({plan.get_sqltext(self)})"

    def compileSql(self, maintable, columns, distinct='', joins=None, where=None,
                   group_by=None, having=None, order_by=None, limit=None, offset=None,
                   for_update=False, maintable_as='t0'):
        if for_update:
            self._require('for_update')
        if isinstance(for_update, str):
            raise UnsupportedFeatureError(f'for_update={for_update} is not available on SQLite')
        if offset and not limit:
            limit = 9223372036854775807
        return super().compileSql(maintable, columns, distinct, joins, where, group_by,
                                  having, order_by, limit, offset, False, maintable_as)

    def create_unique_index(self, schema, table, column):
        """SQLite names the index in the table's schema and leaves the table unqualified."""
        return (f'CREATE UNIQUE INDEX {self.adaptSqlName(schema)}.{self.adaptSqlName(table + "_" + column)} '
                f'ON {self.adaptSqlName(table)} ({self.adaptSqlName(column)})')

    def table_columns_sql(self):
        """``(name, is_text)`` of the columns of table ``:table`` in schema ``:schema``; CTAS declares text as TEXT."""
        return "SELECT name, type = 'TEXT' FROM pragma_table_info(:table, :schema) ORDER BY cid"

    def string_agg(self, fieldpath, separator):
        return f"group_concat({fieldpath},{sql_literal(separator)})"

    def ageAtDate(self, dateColumn, dateArg=None, timeUnit='day'):
        raise UnsupportedFeatureError('SQLite does not support ageAtDate: the legacy SQL needs EXTRACT(EPOCH ...)')

    def mask_field_sql(self, field, mode='2-4', placeholder='*'):
        """Legacy SQLite masking expression; SQLite has no repeat(), so a mask string is cut."""
        placeholder = placeholder.replace("'", "''")
        max_mask_chars = 100  # Maximum mask length supported
        mask_base = '*' * max_mask_chars

        if mode == 'email':
            # Mask local part of email, keep domain visible (default 2 chars visible at start)
            sql_formula = f"""
                CASE
                    WHEN instr({field}, '@') > 0 THEN
                        substr({field}, 1, 2) ||
                        replace(substr('{mask_base}', 1, max(instr({field}, '@') - 1 - 2, 0)), '*', '{placeholder}') ||
                        substr({field}, instr({field}, '@'))
                    ELSE
                        {field}
                END
            """.strip()

        elif mode == 'creditcard':
            # Show only last 4 digits
            sql_formula = f"""
                CASE
                    WHEN length({field}) > 4 THEN
                        replace(substr('{mask_base}', 1, length({field}) - 4), '*', '{placeholder}') ||
                        substr({field}, -4)
                    ELSE
                        {field}
                END
            """.strip()

        elif mode == 'phone':
            # Keep country code (3 chars) and last 3 digits visible
            sql_formula = f"""
                CASE
                    WHEN length({field}) > 6 THEN
                        substr({field}, 1, 3) ||
                        replace(substr('{mask_base}', 1, length({field}) - 6), '*', '{placeholder}') ||
                        substr({field}, -3)
                    ELSE
                        {field}
                END
            """.strip()

        else:
            visible_start, visible_end = mask_bounds(mode)
            sql_formula = f"""
                CASE
                    WHEN length({field}) > {visible_start + visible_end} THEN
                        substr({field}, 1, {visible_start}) ||
                        replace(substr('{mask_base}', 1, length({field}) - {visible_start} - {visible_end}), '*', '{placeholder}') ||
                        substr({field}, -{visible_end})
                    ELSE
                        {field}
                END
            """.strip()

        return sql_formula
