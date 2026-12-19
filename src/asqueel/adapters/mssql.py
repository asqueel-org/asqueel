"""Microsoft SQL Server adapter on pymssql.

pymssql is the driver asqueel-migration uses for SQL Server. Its ``pyformat``
paramstyle takes ``%(name)s`` bindings, as psycopg, without the ``%%`` escape. Identifiers are ANSI
``"…"``: pymssql opens every connection with ``QUOTED_IDENTIFIER ON``.

SQL that the shared compilers write in a form T-SQL lacks raises
``UnsupportedFeatureError`` here: ``||``, ``~*``/``REGEXP``, ``LOCK``,
row-value ``IN`` and ordered row-source aggregates.
"""
from __future__ import annotations

import re

from ..contracts import UnsupportedFeatureError
from .._legacy_sql import split_sql
from .._sql_parameters import parameter_matches
from .._sql_predicates import VALUE_TOKEN, is_predicate
from .base import SqlDbAdapter as SqlDbBaseAdapter, _TIME_UNITS


#: T-SQL operators outside literals, identifiers and comments.
_OPERATOR = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\[(?:\]\]|[^\]])*\]"
    r"|--[^\r\n]*|/\*[\s\S]*?\*/"
    r"|(?P<operator>\|\||~\*|(?<![\w:$@])(?:ILIKE|REGEXP)(?![\w$]))",
    re.I,
)
#: A row-value IN: ``("a","b") IN (``.
_ROW_IN = re.compile(r'\(\s*"(?:""|[^"])*"(?:\s*,\s*"(?:""|[^"])*")+\s*\)\s*IN\s*\(', re.I)
_LOCK = re.compile(r'\s*LOCK\s', re.I)
#: What pymssql substitutes with a mapping, anywhere in the statement: it has no escape for it.
_PYFORMAT = re.compile(r'%\(([^\)]+)\)[sd]')

def _boolean_conditions(sql, fields, *, condition=False):
    """Use a bit as a condition only where a complete predicate is expected."""
    tokens = [m for m in VALUE_TOKEN.finditer(sql) if m.lastgroup != 'comment']
    result = []
    start = 0
    for i, token in enumerate(tokens):
        if not token[0].startswith('"') or i + 2 >= len(tokens):
            continue
        end = tokens[i + 2].end()
        field = sql[token.start():end]
        if field not in fields:
            continue
        left, right = i - 1, i + 3
        while left >= 0 and tokens[left][0] == '(':
            left -= 1
        while right < len(tokens) and tokens[right][0] == ')':
            right += 1
        before = tokens[left][0].upper() if left >= 0 else ''
        after = tokens[right][0].upper() if right < len(tokens) else ''
        if before not in ('NOT', 'AND', 'OR', 'WHEN') and not (condition and not before):
            continue
        if after not in ('', 'AND', 'OR', 'THEN', 'AS', ','):
            continue
        result.extend((sql[start:token.start()], f'({field} = 1)'))
        start = end
    return ''.join((*result, sql[start:]))


def _project_predicates(columns):
    items = split_sql(columns)
    for index, column in enumerate(items):
        parts = split_sql(column, ' AS ')
        expr = parts[0].strip()
        if is_predicate(expr):
            # A comparison with NULL can be UNKNOWN. Neither WHEN matches
            # in that case, so the resulting value remains SQL NULL.
            parts[0] = f'CASE WHEN {expr} THEN 1 WHEN NOT ({expr}) THEN 0 END'
            items[index] = ' AS '.join(parts)
    return ','.join(items)


_CONNECT_OPTIONS = frozenset({
    'host', 'server', 'port', 'user', 'password', 'dbname', 'timeout',
    'login_timeout', 'charset', 'appname', 'tds_version',
})


class SqlDbAdapter(SqlDbBaseAdapter):
    """SQL Server SQL and pymssql named parameter bindings."""

    dialect = 'mssql'
    binding = 'pymssql_named'
    ordered_subquery_suffix = '\nOFFSET 0 ROWS'
    requires_exists_value = True
    share_exists_source = True
    capabilities = frozenset({
        'select', 'insert', 'update', 'delete', 'left_join', 'limit', 'offset',
        'default_values', 'for_update',
    })

    def connect(self, conninfo='', **kwargs):
        if conninfo:
            raise ValueError('SQL Server takes connection fields (host, port, user, password, dbname), not a conninfo string')
        if 'foreignKeys' in kwargs:
            raise ValueError('foreignKeys is a SQLite connection option, not available on SQL Server')
        if kwargs.get('autocommit'):
            raise ValueError('autocommit is incompatible with explicit transactions')
        unknown = set(kwargs) - _CONNECT_OPTIONS
        if unknown:
            raise ValueError(f'Unsupported SQL Server options: {sorted(unknown)}')
        # pymssql is the SQL Server extra: imported only when connecting.
        import pymssql

        if 'dbname' in kwargs:
            kwargs['database'] = kwargs.pop('dbname')
        # TDS 7.3 or later returns date, time and datetime2 as Python values.
        kwargs.setdefault('tds_version', '7.4')
        return pymssql.connect(autocommit=False, **kwargs)

    def setConstraintsDeferred(self):
        raise UnsupportedFeatureError('SQL Server has no deferrable constraints')

    def analyze(self):
        """Legacy analyze: the statistics of the whole database, in the current transaction."""
        self.dbroot.execute('EXEC sp_updatestats').close()

    def vacuum(self, table='', full=False):
        raise UnsupportedFeatureError('SQL Server has no VACUUM')

    def adaptSqlName(self, name: str) -> str:
        quoted = super().adaptSqlName(name)
        if len(name) > 128:
            raise ValueError('SQL Server identifiers must not exceed 128 characters')
        return quoted

    def boolean_inputs(self, plan, fields):
        plan.where = _boolean_conditions(plan.where, fields, condition=True)
        plan.having = _boolean_conditions(plan.having, fields, condition=True)
        plan.columns = ','.join(
            _boolean_conditions(column, fields, condition=is_predicate(split_sql(column, ' AS ')[0]))
            for column in split_sql(plan.columns)
        )

    def exists_value(self, predicate: str) -> str:
        return f'CASE WHEN {predicate.strip()} THEN 1 ELSE 0 END'

    def exists_source(self, name, predicate):
        """Project exactly one flag per parent even when no child matches."""
        alias = self.adaptSqlName(name)
        column = self.adaptSqlName(name + '_hit')
        join = f'CROSS APPLY (SELECT {self.exists_value(predicate)} AS {column}) AS {alias}'
        return join, f'({alias}.{column}=1)', f'{alias}.{column}'

    # ------------------------------------------------------------------
    #  Statement preparation
    # ------------------------------------------------------------------

    def prepareSqlText(self, sql, kwargs):
        """Named arguments as pymssql ``%(name)s``; ILIKE as LIKE; IS TRUE/FALSE on bit."""
        if _LOCK.match(sql):
            raise UnsupportedFeatureError('SQL Server has no LOCK statement')
        if _ROW_IN.search(sql):
            raise UnsupportedFeatureError('SQL Server has no row-value IN')
        sql = self.adaptTupleListSet(sql, kwargs)
        sql = _OPERATOR.sub(self._operator, sql)
        sql = re.sub(r'(\(*)(["\w]["\w.]*) +IS +(NOT +)?(TRUE|FALSE)',
                     self._booleanSubCb, sql, flags=re.I)
        return self._pyformat(sql), kwargs

    def _pyformat(self, sql):
        """Named arguments as ``%(name)s``; any other text pymssql would read as a binding raises.

        pymssql takes ``%%`` as two characters, so every other ``%`` stays as written.
        """
        result = ''
        bindings = set()
        position = 0
        for match in parameter_matches(sql, self.dialect):
            result += sql[position:match.start()]
            placeholder = '%(' + match['parameter'] + ')s'
            bindings.add((len(result), len(result) + len(placeholder)))
            result += placeholder
            position = match.end()
        result += sql[position:]
        if any(found.span() not in bindings for found in _PYFORMAT.finditer(result)):
            raise UnsupportedFeatureError('pymssql reads %(name)s or %(name)d outside a binding as a binding')
        return result

    @staticmethod
    def _operator(match):
        operator = match['operator']
        if not operator:
            return match[0]
        if operator.upper() == 'ILIKE':
            # LIKE follows the column collation, case-insensitive by default.
            return 'LIKE'
        if operator == '||':
            raise UnsupportedFeatureError('SQL Server has no || concatenation operator')
        raise UnsupportedFeatureError(f'SQL Server has no {operator} regular expression operator')

    def _booleanSubCb(self, match):
        """gnrsqlite._booleanSubCb, as the SQLite adapter: bit columns hold 1 or 0."""
        prefix, expr, is_not, truth = match.groups()
        value = '1' if truth.upper() == 'TRUE' else '0'
        if is_not:
            return '%s(%s IS NULL OR %s !=%s)' % (prefix, expr, expr, value)
        return '%s(%s IS NOT NULL AND %s =%s)' % (prefix, expr, expr, value)

    def can_pick_member(self, column):
        return super().can_pick_member(column) and column.dtype != 'T'

    def extract_part(self, part, field):
        return f'DATEPART({part}, {field})'

    def choice_order(self, expression, direction):
        return f"CASE WHEN {expression} IS NULL THEN 1 ELSE 0 END, {expression} {direction}"

    def choice_join(self, plan, alias, keys, *, physical_table=None):
        return f"OUTER APPLY ({plan.get_sqltext(self)}) AS {alias}"

    def compileSql(self, maintable, columns, distinct='', joins=None, where=None,
                   group_by=None, having=None, order_by=None, limit=None, offset=None,
                   for_update=False, maintable_as='t0'):
        """``TOP``, or ``OFFSET … FETCH`` after ORDER BY; FOR UPDATE as table hints."""
        self._require('select')
        if not columns.strip():
            raise ValueError('SELECT needs result columns')
        for name, value in (('limit', limit), ('offset', offset)):
            if value and (type(value) is not int or value < 0):
                raise ValueError(f'{name} must be a nonnegative integer')
            if value:
                self._require(name)
        if for_update:
            self._require('for_update')
        if isinstance(for_update, str):
            raise UnsupportedFeatureError(f'for_update={for_update} is not available on SQL Server')
        top = f'TOP ({limit}) ' if limit and not offset else ''
        hints = ' WITH (UPDLOCK, ROWLOCK)' if for_update else ''
        columns = _project_predicates(columns)
        result = [f'SELECT {distinct}{top}{columns}',
                  f' FROM {maintable} AS {self.adaptSqlName(maintable_as)}{hints}']
        for join in joins or ():
            self._require('left_join')
            result.append(f'       {join}')
        if offset and not order_by:
            # OFFSET needs an ORDER BY; this one keeps the server's row order.
            order_by = '(SELECT NULL)'
        for name, value in (('WHERE', where), ('GROUP BY', group_by), ('HAVING', having),
                            ('ORDER BY', order_by)):
            if value:
                result.append(f'{name} {value}')
        if offset:
            result.append(f'OFFSET {offset} ROWS')
            if limit:
                result.append(f'FETCH NEXT {limit} ROWS ONLY')
        return '\n'.join(result)

    # ------------------------------------------------------------------
    #  SQL functions for table formulas
    # ------------------------------------------------------------------

    def string_join(self, expressions, separator):
        """CONCAT_WS skips NULL terms and keeps empty strings, as legacy string_join."""
        if not expressions:
            return "''"
        literal = "'" + separator.replace("'", "''") + "'"
        # CONCAT_WS takes at least two terms; NULL adds nothing.
        terms = expressions if len(expressions) > 1 else [*expressions, 'NULL']
        return f"CONCAT_WS({literal}, {', '.join(terms)})"

    def ageAtDate(self, dateColumn, dateArg=None, timeUnit='day'):
        """Legacy ageAtDate: seconds from dateColumn to :dateArg, rounded in timeUnit."""
        if timeUnit not in _TIME_UNITS:
            raise ValueError(f'ageAtDate: unknown timeUnit {timeUnit!r}; use one of {sorted(_TIME_UNITS)}')
        dateArg = dateArg or 'env_workdate'
        # PostgreSQL rounds the numeric quotient when it casts it to bigint.
        return ('CAST(ROUND(DATEDIFF_BIG(second, %s, CAST(:%s AS date)) / CAST(%i AS numeric(38, 10)), 0) AS bigint)'
                % (dateColumn, dateArg, _TIME_UNITS[timeUnit]))

    def bag_item_formula(self, bagcolumn, dtype):
        raise UnsupportedFeatureError('SQL Server does not support legacy bagItemColumn XPath extraction')

    def join_sql_subquery(self, sql, alias):
        raise UnsupportedFeatureError('SQL Server does not support ordered join aggregates')

    def json_sql_subquery(self, sql, alias, columns):
        raise UnsupportedFeatureError('SQL Server does not support to_json subqueries')

    def xml_sql_subquery(self, sql, alias, columns):
        raise UnsupportedFeatureError('SQL Server does not support to_xml (Bag XML)')

    def aggregate_sql_subquery(self, sql, mode, alias, columns):
        raise UnsupportedFeatureError(f'SQL Server does not support legacy subQueryColumn mode={mode!r}')
