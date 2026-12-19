"""Base adapter, after legacy ``_gnrbaseadapter.SqlDbAdapter``.

The database is the abstraction; the adapter adapts it to one implementation:
SQL text, quoting, capabilities, connection, cursor and value conversion.
Backend modules override what differs.
"""
from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

from ..compiler import QueryCompiler
from ..contracts import CompiledQuery, UnsupportedFeatureError
from ..environment import environment_arguments
from .._sql_parameters import collection_matches, parameter_matches, substitute_parameters


def prepare_arguments(sql, sqlargs, snapshot, dialect='postgres'):
    """The value preparation from legacy execute, without connection/store lifecycle."""
    keys = {m['parameter'][4:] for m in parameter_matches(sql, dialect)
            if m['parameter'].startswith('env_')}
    params = environment_arguments(keys, snapshot)
    if snapshot.get('storename'):
        params['env_storename'] = snapshot['storename']
    keys = {key for key in keys if 'env_' + key not in (sqlargs or {})}
    params.update(sqlargs or {})
    for key, value in params.items():
        params[key] = _argument_value(value)
    return params, keys


def _argument_value(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8')
    if isinstance(value, str) and value.startswith((r'\$', r'\@')):
        return value[1:]
    return value


#: Legacy ageAtDate time units, in seconds.
_TIME_UNITS = dict(year=365 * 24 * 60 * 60, month=int(365 * 24 * 60 * 60 / 12), week=7 * 24 * 60 * 60,
                   day=24 * 60 * 60, hour=60 * 60, minute=60, second=1)


def sql_literal(text):
    return "'" + text.replace("'", "''") + "'"


def mask_bounds(mode):
    """Visible characters at start and end of an 'N-M' mask_field_sql mode."""
    parts = mode.split('-')
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise ValueError(f"mask_field_sql: unknown mode {mode!r}; use 'email', 'creditcard', 'phone' or 'N-M'")
    return int(parts[0]), int(parts[1])


class SqlDbAdapter:
    """Common SQL; each backend adapter overrides its own peculiarities."""

    dialect = ''
    binding = ''
    #: Required after ORDER BY in a derived table without a limit or offset.
    ordered_subquery_suffix = ''
    requires_exists_value = False
    share_exists_source = False
    # Opt in to a derived SELECT for disjunctions. Some optimizers need a
    # dialect-specific suffix to keep the two SELECT scopes separate.
    exists_derived_suffix: str | None = None
    capabilities: frozenset[str] = frozenset()
    #: ``onUpdate_sql`` of a relation that does not declare one, as legacy.
    on_update_sql_default: str | None = 'cascade'

    def read_compiler(self, model, db):
        return QueryCompiler(model, self, _db=db)

    def extract_part(self, part, field):
        return f'EXTRACT({part} FROM {field})'

    def year_range(self, field, year, column):
        return None

    def choice_order(self, expression, direction):
        return f"{expression} {direction} NULLS LAST"

    def choice_join(self, plan, alias, keys, *, physical_table=None):
        return f"LEFT JOIN LATERAL ({plan.get_sqltext(self)}) AS {alias} ON true"

    def collection_join(self, source, rows, outer, alias, owner, projected, target, windows):
        rows.columns = rows.columns.replace('\x00partition\x00', '')
        rows.maintable = f'({source.get_sqltext(self)})'
        return self.query_choice_join(rows, outer, alias, owner)

    def can_pick_member(self, column):
        return column.dtype in ('A', 'C', 'T', 'I', 'L', 'N', 'R', 'D', 'H', 'DH')

    def picked_value(self, test, value):
        return f'MAX(CASE WHEN {test} THEN {value} END)'

    def collection_json(self, fields, position, windows):
        raise UnsupportedFeatureError(f'{self.dialect}: ordered to_json is not available')

    def collection_json_default(self, value):
        return f"COALESCE({value}, '[]')"

    def json_arguments(self, fields):
        return ', '.join("'" + name.replace("'", "''") + "', " + value for name, value in fields)

    def query_choice_join(self, source, outer, alias, owner):
        outer.maintable = f"({source.get_sqltext(self)})"
        return self.choice_join(outer, alias, ())

    def join_predicate(self, condition: str) -> str:
        """A model predicate resolved against both sides of a LEFT JOIN."""
        return condition

    def exists_literal(self, value: bool) -> str:
        """Value of an existence test already decided by a mandatory predicate."""
        return '1' if value else '0'

    def boolean_inputs(self, plan, fields):
        """Adapt projected boolean values used as predicates in a consuming SELECT."""

    def exists_value(self, predicate: str) -> str:
        """Expression for a complete EXISTS or NOT EXISTS used as a value."""
        return predicate

    def __init__(self, dbroot, **options):
        self.dbroot = dbroot
        capabilities = options.pop('capabilities', None)
        if options:
            raise ValueError(f'Unknown adapter options: {sorted(options)}')
        if capabilities is not None:
            unknown = set(capabilities) - type(self).capabilities
            if unknown:
                raise ValueError(f'Unknown {self.dialect} capabilities: {sorted(unknown)}')
            self.capabilities = frozenset(capabilities)

    def _require(self, capability):
        if capability not in self.capabilities:
            raise UnsupportedFeatureError(f'{self.dialect}: unsupported capability {capability}')

    def asTranslator(self, as_: str) -> str:
        """Quote a result name after the compiler allocates automatic aliases."""
        return '"' + as_.replace('"', '""') + '"'

    def adaptSqlName(self, name: str) -> str:
        if not isinstance(name, str) or not name or '\x00' in name:
            raise ValueError('SQL identifiers must be nonempty strings without NUL')
        return '"' + name.replace('"', '""') + '"'

    def string_join(self, expressions: list[str], separator: str) -> str:
        """Legacy string_join: skip NULL terms, keep empty strings."""
        literal = "'" + separator.replace("'", "''") + "'"
        return f"array_to_string(ARRAY[{', '.join(expressions)}]::text[], {literal})"

    def concat_template(self, parts: list[tuple[str, bool]]) -> str:
        """#TEMPLATE: literal text and expressions; a NULL expression gives ''."""
        terms = [f"'{text.replace(chr(39), chr(39) * 2)}'" if literal else text
                 for text, literal in parts]
        return f"concat({', '.join(terms)})" if terms else "''"

    def join_sql_subquery(self, sql, alias):
        """Concatenate an ordered row source, preserving empty-value positions."""
        row = self.adaptSqlName(alias)
        return (f"(SELECT COALESCE(string_agg({row}.value, {row}.separator), '') "
                f'FROM ({sql}) AS {row})')

    def create_table_as(self, schema, table, sql):
        """The statement that materializes ``sql`` as the table of a cached fetch."""
        return f'CREATE TABLE {self.adaptSqlName(schema)}.{self.adaptSqlName(table)} AS {sql}'

    def cached_fetch_lock(self):
        """SQL that serializes the writers of one cached fetch ``:key``, or None.

        None where the locked catalog read that follows already serializes them.
        """
        return None

    def compileSql(self, maintable, columns, distinct='', joins=None, where=None,
                   group_by=None, having=None, order_by=None, limit=None, offset=None,
                   for_update=False, maintable_as='t0'):
        """Legacy compileSql over resolved strings."""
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
        result = [f'SELECT {distinct}{columns}',
                  f' FROM {maintable} AS {self.adaptSqlName(maintable_as)}']
        for join in joins or ():
            self._require('left_join')
            result.append(f'       {join}')
        for name, value in (('WHERE', where), ('GROUP BY', group_by), ('HAVING', having),
                            ('ORDER BY', order_by)):
            if value:
                result.append(f'{name} {value}')
        # GenroPy _smartappend: a falsy limit or offset emits no clause.
        if limit:
            result.append(f'LIMIT {limit}')
        if offset:
            result.append(f'OFFSET {offset}')
        if for_update:
            result.append(f'FOR UPDATE OF {maintable_as}' + (f' {for_update}' if isinstance(for_update, str) else ''))
        return '\n'.join(result)

    # ------------------------------------------------------------------
    #  Statement preparation, after legacy execute and prepareSqlText
    # ------------------------------------------------------------------

    def prepare_sql(self, sql, sqlargs, snapshot) -> CompiledQuery:
        params, keys = prepare_arguments(sql, sqlargs, snapshot, self.dialect)
        # execute shields escaped colons before adapter.prepareSqlText, then restores.
        sql = sql.replace(r'\:', chr(1))
        used = {m['parameter'] for m in parameter_matches(sql, self.dialect)}
        # GenroPy 5ddb6813dc defaults missing bindings to None. Materialize them
        # before CompiledQuery freezes the mapping and execution copies it to a dict.
        for name in sorted(used):
            params.setdefault(name, None)
        collections = {m['parameter'] for m, _, _ in collection_matches(sql, self.dialect)} if used else set()
        for name in collections:
            value = params[name]
            if isinstance(value, (list, tuple, set, frozenset)):
                params[name] = list(value)
            elif value is not None:
                raise ValueError(f'Expected a collection for {name}')
        template = None
        if collections and self.dialect not in ('postgres', 'duckdb'):
            template = (sql, MappingProxyType(params.copy()))
        sql, params = self.prepareSqlText(sql, params)
        sql = sql.replace(chr(1), ':')
        return CompiledQuery(sql, params, dialect=self.dialect, binding=self.binding,
                             collection_parameters=tuple(sorted(collections)), expansion_template=template,
                             environment_keys=tuple(sorted(keys)), input_parameters=tuple(sorted(used)))

    def rebind(self, compiled, values, *, expand):
        """Apply one execution's overrides, formatting variable-length SQL only when needed."""
        overrides = self.execution_values(values)
        if expand and compiled.expansion_template:
            sql, defaults = compiled.expansion_template
            sql, params = self.prepareSqlText(sql, {**defaults, **overrides})
            return replace(compiled, sql=sql.replace(chr(1), ':'), params=params, missing_parameters=())
        return replace(compiled, params={**compiled.params, **overrides}, missing_parameters=())

    def execution_values(self, values):
        """Adapt overrides for SQL already prepared by this adapter."""
        return {self.parameter_name(k): _argument_value(v) for k, v in values.items()}

    def parameter_name(self, name):
        """Key of an Asqueel binding in the prepared driver parameter mapping."""
        return name

    def prepareSqlText(self, sql, kwargs):
        """Legacy prepareSqlText: backend syntax and parameters; returns (sql, kwargs)."""
        return self.adaptTupleListSet(sql, kwargs), kwargs

    def adaptTupleListSet(self, sql, sqlargs):
        """Expand each collection once in a namespace disjoint from caller bindings."""
        replacements = {}
        serial = 0
        for key, values in list(sqlargs.items()):
            if not isinstance(values, (list, tuple, set, frozenset)):
                continue
            serial += 1
            names = [f'__asq_l{serial}_{i}' for i in range(len(values))]
            while any(name in sqlargs for name in names):
                serial += 1
                names = [f'__asq_l{serial}_{i}' for i in range(len(values))]
            sqlargs.pop(key)
            sqlargs.update(zip(names, values))
            replacements[key] = ('(' + ','.join(':' + name for name in names) + ')'
                                 if names else '(SELECT NULL WHERE 1=0)')
        if not replacements:
            return sql
        return substitute_parameters(sql, lambda m: replacements.get(m['parameter'], m[0]), self.dialect)

    # ------------------------------------------------------------------
    #  Connection and cursor
    # ------------------------------------------------------------------

    def validate(self, query: CompiledQuery) -> None:
        if not isinstance(query, CompiledQuery):
            raise TypeError('execute requires a CompiledQuery')
        if (query.dialect, query.binding) != (self.dialect, self.binding):
            raise ValueError(
                f'Query profile {query.dialect}/{query.binding} does not match '
                f'adapter profile {self.dialect}/{self.binding}')

    def cursor(self, connection, cursorname=None):
        """A driver cursor; ``cursorname`` asks for a server-side cursor where the backend has one."""
        return connection.cursor()

    def _params(self, params):
        return dict(params)

    def execute(self, connection, query: CompiledQuery, cursorname=None):
        """Execute ``query`` and return the open driver cursor; the caller closes it."""
        self.validate(query)
        cursor = self.cursor(connection, cursorname)
        cursor.execute(query.sql, self._params(query.params))
        return cursor

    def executemany(self, connection, query: CompiledQuery, params_seq):
        """One statement, one parameter mapping per execution; returns the driver cursor."""
        self.validate(query)
        cursor = self.cursor(connection)
        cursor.executemany(query.sql, [self._params(params) for params in params_seq])
        return cursor

    def commit(self, connection) -> None:
        connection.commit()

    def rollback(self, connection) -> None:
        connection.rollback()

    def close(self, connection) -> None:
        connection.close()

    def setLocale(self, locale):
        """Legacy setLocale: no effect on the connection."""

    def setConstraintsDeferred(self):
        """Defer the deferrable constraints of the current transaction."""
        self.dbroot.execute('SET CONSTRAINTS ALL DEFERRED').close()

    def analyze(self):
        """Legacy analyze: ANALYZE in the current transaction."""
        self.dbroot.execute('ANALYZE').close()

    # ------------------------------------------------------------------
    #  SQL functions for table formulas, as legacy
    # ------------------------------------------------------------------

    def string_agg(self, fieldpath, separator):
        """Legacy string_agg: a string_agg() SQL expression."""
        return f"string_agg({fieldpath},{sql_literal(separator)})"

    def unaccentFormula(self, field):
        """Legacy unaccentFormula: the field unchanged where the backend has no unaccent."""
        return field

    def ageAtDate(self, dateColumn, dateArg=None, timeUnit='day'):
        """Legacy ageAtDate: age of dateColumn at :dateArg (default the workdate) in timeUnit."""
        if timeUnit not in _TIME_UNITS:
            raise ValueError(f'ageAtDate: unknown timeUnit {timeUnit!r}; use one of {sorted(_TIME_UNITS)}')
        dateArg = dateArg or 'env_workdate'
        return ('CAST((EXTRACT (EPOCH FROM(cast(:%s as date))) -  \n'
                '                        EXTRACT (EPOCH FROM(%s)))/%i as bigint)'
                % (dateArg, dateColumn, _TIME_UNITS[timeUnit]))

    def mask_field_sql(self, field, mode='2-4', placeholder='*'):
        """Legacy mask_field_sql: modes 'email', 'creditcard', 'phone' or 'N-M'."""
        raise UnsupportedFeatureError(f'{self.dialect}: mask_field_sql is not available in this release')
