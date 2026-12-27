"""Legacy SELECT algorithm over DbTableObj.relations, without descriptor plans.

Reference: fa35e5ad compiledQuery/getFieldAlias/_findRelationAlias/
_getRelationAlias. The agreed exception is many-side traversal: no exploding
rows or implicit DISTINCT. Many aggregates use correlated scalar SELECTs.
"""
from collections.abc import Mapping
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from itertools import count
from types import MappingProxyType
import re
from typing import Any

from genro_toolbox import extract_kwargs

from ._legacy_sql import FieldReferences, embed_field_parameters, projection_columns, split_sql, _bag_item_path, _in_range
from .contracts import ResultColumn, RowPolicies, UnsupportedFeatureError
from .fulltext_query import TextSearch
from .object_tree import DbModel
from .common import split_names
from ._projection_names import REQUIRES_ALIAS, choice_name, measure_name, path_name
from ._row_choice import Selection, ordering, selection
from ._sql_bindings import SqlBindings
from ._sql_parameters import parameter_matches
from ._sql_predicates import expression_dtype
from ._subquery_registry import SubqueryRegistry, reusable_exists, reuse_projected_order
from ._dependencies import FieldUse, collect
from ._expressions import DatePart, local_expression
from ._pivot import expand_measures
from ._many_aggregates import SCALAR_AGGREGATES, aggregate_columns, scalar_aggregate
from .sql_compiled_query import SqlCompiledQuery


# New, explicitly agreed call boundary. It does not replace legacy field parsing.
def column_ui(path: str, ui: Mapping[str, Mapping[str, Any]] | None) -> dict[str, Any]:
    """Apply the path overlay."""
    result: dict[str, Any] = dict((ui or {}).get(path, {}))
    forbidden = {'dtype', 'formula', 'sql_name', 'notnull', 'unique', 'pkey'} & result.keys()
    if forbidden:
        raise ValueError(f'UI metadata cannot override column semantics: {sorted(forbidden)}')
    return result


def model_result_column(column, name):
    """Keep declared labels, including alias overrides, before resolving to the source name."""
    labels = {key: column.attributes[key] for key in ('name_long', 'name_short')
              if column.attributes.get(key) is not None}
    return ResultColumn(name, column.dtype, column.fullname, labels, column.attributes.get("encrypted"))


def _subquery_definition(value, label):
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f'{label}: subquery method reference must be nonempty')
        return value  # Resolve on the current SELECT's table, only at compilation.
    if not isinstance(value, Mapping):
        raise ValueError(f'{label}: subquery must be a mapping')
    for required in ('table', 'where'):
        field = value.get(required)
        if not isinstance(field, str) or not field.strip():
            raise ValueError(f'{label}: subquery requires nonempty {required}')
    return deepcopy(dict(value))


def _formula_definition(metadata, label):
    """Legacy formula, select or exists; named select_*/exists_* subqueries map to (definition, exists)."""
    formula = metadata.get('sql_formula')
    select, exists = metadata.get('select'), metadata.get('exists')
    if formula is True:
        raise UnsupportedFeatureError(f'{label}: SQL formula method callbacks are unsupported')
    if formula is not None and (not isinstance(formula, str) or not formula.strip()):
        raise ValueError(f'{label}: sql_formula must be a nonempty string')
    if formula is not None and (select is not None or exists is not None):
        raise ValueError(f'{label}: sql_formula cannot be combined with select or exists')
    if sum(value is not None for value in (formula, select, exists)) != 1:
        raise ValueError(f'{label}: specify exactly one of sql_formula, select, exists')
    subqueries = {}
    for prefix in ('select_', 'exists_'):
        for key, value in metadata.items():
            if not key.startswith(prefix):
                continue
            name = key[len(prefix):]
            if name in subqueries:
                raise ValueError(f'{label}: select_{name} and exists_{name} share the name {name}')
            subqueries[name] = (_subquery_definition(value, f'{label}.{key}'), prefix == 'exists_')
    if subqueries and formula is None:
        raise ValueError(f'{label}: named subqueries require sql_formula')
    for name in subqueries:
        if not re.search(r'#' + re.escape(name) + r'\b', formula):
            raise ValueError(f'{label}: unused named subquery {name!r}')
    return (formula,
            _subquery_definition(select, f'{label}.select') if select is not None else None,
            _subquery_definition(exists, f'{label}.exists') if exists is not None else None,
            subqueries)


@extract_kwargs(var=True)
def _formula_parameters(label, *, var_kwargs=None, **attributes):
    """Existing var_* declarations, scoped locally."""
    local = dict(var_kwargs or {})
    if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_]\w*', name)
           for name in local):
        raise ValueError(f'{label}: formula parameters require valid names')
    return local


def _policy_field(value, label: str) -> str:
    if not isinstance(value, str) or not value or '\x00' in value:
        raise ValueError(f'{label} must name a column or forward relation path')
    if value.startswith('$"'):
        if not re.fullmatch(r'\$"(?:[^"]|"")+"', value):
            raise ValueError(f'{label}: malformed quoted field')
        return value[2:-1].replace('""', '"')
    return value[1:] if value.startswith('$') else value


def _parse_row_policies(attributes: Mapping[str, Any]) -> RowPolicies:
    return RowPolicies(**{target: _policy_field(attributes[key], key) for key, target in (
        ('draftField', 'draft_field'), ('logicalDeletionField', 'logical_deletion_field'))
        if attributes.get(key)})


_AGGREGATE_CALLS = {'aggregate'}
_ROW_CHOICES = {'@min', '@max', '@'}
_MANY_CALL = re.compile(r'(@\w+(?:\.@?\w+)*)\.(@min|@max|@|\w+)\s*\(|(?P<direct>@)\s*\(')
_CALL_BOUNDARIES = re.compile(r"'[^']*'|\"[^\"]*\"|[()]")
_THIS = re.compile(r'#THIS\.([\w\.@]+)')
_IN_RANGE = re.compile(r"#IN_RANGE\s*\(\s*((?:\$|@|\:)?[\w\.\@]+)\s*,\s*((?:\$|@|\:)?[\w\.\@]+)\s*,\s*((?:\$|@|\:)?[\w\.\@]+)\s*\)\s*", re.MULTILINE)
_PERIOD = re.compile(r"#PERIOD\s*\(\s*((?:\$|@)?[\w\.\@]+)\s*,\s*:?(\w+)\)")
_BAG = re.compile(r"#BAG\s*\(\s*((?:\$|@)?[\w\.\@]+)\s*\)(\s*AS\s*(\w*))?")
_BAGCOLS = re.compile(r"#BAGCOLS\s*\(\s*((?:\$|@)?[\w\.\@]+)\s*\)(\s*AS\s*(\w*))?")
_ENV = re.compile(r"#ENV\(([^,)]+)(,[^),]+)?\)")
_TEMPLATE = re.compile(r'#TEMPLATE\s*\(')
_TEMPLATE_LITERAL = re.compile(r"\s*'((?:[^']|'')*)'\s*", re.S)
_TEMPLATE_ARGUMENT = re.compile(r'(.+)\s+as\s+(\w+)\s*', re.I | re.S)
_TEMPLATE_MARK = '$'
_TEMPLATE_FIELD = re.compile(re.escape(_TEMPLATE_MARK) + r'(?:\{(\w+)\}|(' + re.escape(_TEMPLATE_MARK) + r'))?')


def _to_text(value):
    """Legacy gnrstring.toText without locale: None and '' as '', sequences joined with ','."""
    if isinstance(value, (list, tuple)):
        return ','.join(_to_text(item) for item in value)
    return '' if value is None or value == '' else str(value)


def _closing_parenthesis(text, start):
    depth, quote = 1, None
    for position in range(start, len(text)):
        char = text[position]
        if quote:
            if char == quote:
                quote = None
        elif char in '\'"':
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if not depth:
                return position
    raise ValueError('#TEMPLATE: missing closing parenthesis')


_QUOTED_OUTPUT = re.compile(r'\s+AS\s+("(?:[^"]|"")*")\s*$', re.IGNORECASE)


def _protect_output_names(columns):
    """Keep quoted output names out of macro expansion and field discovery."""
    if '"' not in columns:
        return columns, None
    try:
        selected = split_sql(columns)
    except ValueError:
        # Preserve the compiler's diagnostics for malformed many-side calls.
        return columns, None
    prefix = '__asql_alias_'
    while prefix in columns:
        prefix = '_' + prefix
    aliases = {}
    for i, column in enumerate(selected):
        match = _QUOTED_OUTPUT.search(column)
        if match:
            token = f'"{prefix}{i}"'
            aliases[token] = match[1]
            selected[i] = column[:match.start()] + ' AS ' + token
    if not aliases:
        return columns, None
    pattern = re.compile(r'"' + prefix + r'[0-9]+"')

    def restore(sql):
        return pattern.sub(lambda m: aliases.get(m[0], m[0]), sql)

    return ','.join(selected), restore


def expand_templates(text, adapter):
    """#TEMPLATE('${n} - ${s}', $name AS n, $surname AS s) as the adapter's concatenation."""
    match = _TEMPLATE.search(text or '')
    while match:
        end = _closing_parenthesis(text, match.end())
        literal, *arguments = split_sql(text[match.end():end])
        found = _TEMPLATE_LITERAL.fullmatch(literal)
        if not found:
            raise ValueError('#TEMPLATE: the first argument must be a quoted template')
        expressions = {}
        for argument in arguments:
            named = _TEMPLATE_ARGUMENT.fullmatch(argument.strip())
            if not named:
                raise ValueError(f'#TEMPLATE: {argument.strip()!r} needs "AS <name>"')
            if named[2] in expressions:
                raise ValueError(f'#TEMPLATE: duplicate name {named[2]!r}')
            expressions[named[2]] = named[1].strip()
        template, parts, used, last = found[1].replace("''", "'"), [], set(), 0
        for field in _TEMPLATE_FIELD.finditer(template):
            parts.append((template[last:field.start()], True))
            last = field.end()
            if field[2]:
                parts.append((_TEMPLATE_MARK, True))
            elif field[1] in expressions:
                used.add(field[1])
                parts.append((expressions[field[1]], False))
            elif field[1]:
                raise ValueError(f'#TEMPLATE: {_TEMPLATE_MARK}{{{field[1]}}} has no argument')
            else:
                raise ValueError(f'#TEMPLATE: write a literal {_TEMPLATE_MARK} as {_TEMPLATE_MARK * 2}')
        parts.append((template[last:], True))
        if expressions.keys() - used:
            raise ValueError(f'#TEMPLATE: unused arguments {sorted(expressions.keys() - used)}')
        sql = adapter.concat_template([part for part in parts if part != ('', True)])
        text = text[:match.start()] + sql + text[end + 1:]
        match = _TEMPLATE.search(text, match.start() + len(sql))
    return text


def model_join_condition(joiner):
    """GenroPy predicate precedence, shared by SQL joins and record resolvers."""
    condition = joiner.get('join_on') or joiner.get('cnd')
    if condition:
        return _IN_RANGE.sub(lambda match: _in_range(match) + ' ', condition)
    if joiner.get('between'):
        return between_join_condition(joiner['between'])
    return None


def between_join_condition(specification):
    """Legacy half-open interval used by base-table and projected joins."""
    value, low, high = specification.split(';')
    return f"""
                ({low} IS NULL AND {high} IS NOT NULL AND {value}<{high}) OR
                ({low} IS NOT NULL AND {high} IS NULL AND {value}>={low}) OR
                ({low} IS NOT NULL AND {high} IS NOT NULL AND
                    {value} >= {low} AND {value} < {high}) OR
                ({low} IS NULL AND {high} IS NULL)
            """


@dataclass(frozen=True)
class ManySource:
    """An inverse edge before its virtual relation predicates are combined."""
    equality: str
    filters: tuple[str, ...]


@dataclass
class RowChoice:
    steps: list[tuple[str | None, Selection]]
    field: str
    aggregate: str | None = None
    column: Any = None
    origin: Any = None


class _TreeContext:
    registry_class = SubqueryRegistry
    share_exists = True
    as_source = False
    model_source = True
    projection_paths = None

    def __init__(self, model, table, params, adapter, snapshot, *, parent=None,
                 alias_prefix='t', bindings=None, db=None, compiler=None):
        self.text_search = TextSearch()
        self.model, self.table = model, table
        self.db = parent.db if parent is not None else db
        self.compiler = parent.compiler if parent is not None else compiler
        self.adapter, self.snapshot = adapter, snapshot
        self.bindings = bindings if bindings is not None else SqlBindings(params, dialect=adapter.dialect)
        self.params = self.bindings.params
        self.input_origins = self.bindings.inputs
        self.consumed_inputs = self.bindings.consumed
        self.environment_keys = parent.environment_keys if parent else set()
        self.parent = parent
        self.subquery_ids = parent.subquery_ids if parent else count()
        self.scalars = self.registry_class()
        self.alias_prefix = alias_prefix
        self.basealias = alias_prefix + '0'
        self.active_formulas = parent.active_formulas if parent else set()
        self.formula_definitions = parent.formula_definitions if parent else {}
        self.expression_templates = parent.expression_templates if parent else {}
        self.current_reference = None
        self.formula_bindings = {}
        self.period_parameters = {}
        self._many_columns = {}
        self.references = FieldReferences(table.columns, table.virtual_columns, self._many_columns)
        self._many_names = {}
        self.row_choices = {}
        self.row_fields = {}
        self.collection_registry = {}
        self.aliases = {self.sql_fullname(table): self.basealias}
        self.cpl: SqlCompiledQuery = SqlCompiledQuery(self.sql_fullname(table), maintable_as=self.basealias, dialect=adapter.dialect)
        self._join_sink = self.cpl.joins
        self._nested_edges = {}
        self._pending_edges = set()
        self.cpl.relationDict = self.references.paths

    def sql_fullname(self, table):
        quote = self.adapter.adaptSqlName
        return '.'.join(quote(name) for name in (table.sqlschema, table.sqlname) if name)

    @staticmethod
    def physical_column(table, name):
        column = table.columns.get(name)
        if column is not None:
            return column
        if name in table.virtual_columns:
            raise UnsupportedFeatureError(
                f'{table.fullname}.{name}: virtual column in place of a physical column is not available in this release')
        raise ValueError(f'Unknown column {table.fullname}.{name}')

    def field(self, table, alias, name):
        column = self.physical_column(table, name)
        self._remember_field(table, alias, name)
        quote = self.adapter.adaptSqlName
        return '%s.%s' % (quote(alias), quote(column.sqlname))

    def get_field_alias(self, path, curr=None, basealias=None):
        """getFieldAlias: traverse relations, then physical field or alias recursion."""
        if curr is None and path in self._many_columns:
            return self._compile_many_column(self.basealias, self.bindings, **self._many_columns[path])
        curr = self.table.relations if curr is None else curr
        basealias = basealias or self.basealias
        *pathlist, name = path.removeprefix('$').split('.')
        if pathlist:
            basealias, curr = self._find_relation_alias(
                pathlist, curr, basealias)
        table = self.model.table(curr.tbl_name, pkg=curr.pkg_name)
        column = table.virtual_columns.get(name) or table.composites.get(name)
        if column is None:
            return self.field(table, basealias, name)
        key = (table.fullname, name)
        if key in self.active_formulas:
            raise ValueError(f'Cyclic formula/alias: {table.fullname}.{name}')
        self.active_formulas.add(key)
        try:
            if column.attributes.get('relation_path'):
                return self.get_field_alias(column.attributes['relation_path'], curr,
                                            basealias)
            return self.formula(table, column, curr, basealias)
        finally:
            self.active_formulas.remove(key)

    def formula_definition(self, table, column):
        """Legacy method -> attributes -> select_* -> var_*, on a local copy."""
        key = (table.fullname, column.name)
        if key not in self.formula_definitions:
            attrs = deepcopy(column.attributes)
            if column.tag == 'bagItemColumn':
                attrs['sql_formula'] = self.adapter.bag_item_formula(attrs['bagcolumn'], column.dtype)
                attrs['var_calculated_path'] = _bag_item_path(attrs['itempath'])
                definition = _formula_definition(attrs, column.fullname)
            elif column.tag == 'subQueryColumn':
                mode, aggr = attrs.get('mode'), attrs.get('aggr')
                if aggr is not None and mode is not None:
                    raise ValueError(f'{column.fullname}: subQueryColumn takes aggr and mode, not both')
                if mode not in (None, 'json', 'xml'):
                    raise ValueError(f"{column.fullname}: subQueryColumn mode '{mode}' is not valid; use aggr")
                if mode == 'xml' and isinstance(attrs.get('query'), str):
                    raise UnsupportedFeatureError(
                        f'{column.fullname}: legacy XML subQueryColumn requires a query mapping')
                query = _subquery_definition(attrs.get('query'), column.fullname)
                if aggr is not None:
                    aggregates = aggregate_columns(split_sql(aggr), column.fullname)
                    if len(aggregates) != 1:
                        raise ValueError(f'{column.fullname}: subQueryColumn aggr takes one aggregate')
                    (columns, _, attrs['mode'], _), = aggregates
                    query = dict(query, columns=columns)
                definition = (None, query, None, {})
            elif column.tag == 'compositeColumn':
                attrs = {'sql_formula': self.composite_formula(table, column)}
                definition = _formula_definition(attrs, column.fullname)
            elif column.tag == 'formulaColumn':
                if attrs.get('sql_formula') is True:
                    name = 'sql_formula_' + column.name
                    method = getattr(self.dbtable(table), name, None)
                    if not callable(method):
                        raise UnsupportedFeatureError(f'{column.fullname}: missing table method {name}(attr)')
                    attrs['sql_formula'] = method(attrs)
                    if not isinstance(attrs['sql_formula'], str) or not attrs['sql_formula'].strip():
                        raise ValueError(f'{column.fullname}: {name}(attr) must return nonempty SQL')
                definition = _formula_definition(attrs, column.fullname)
            else:
                raise UnsupportedFeatureError(f'{column.fullname}: {column.tag} is not available in this release')
            self.formula_definitions[key] = definition, attrs
        return self.formula_definitions[key]

    @staticmethod
    def composite_formula(table, column):
        """Legacy _buildCompositeColumnFormula: the members as the string '["a", 1]'."""
        chunks = []
        for name in split_names(column.attributes['columns']):
            dtype = table.columns[name].dtype
            if dtype in ('A', 'C', 'T'):
                chunks.append(f""" '"' ||  ${name} || '"' """)
            elif dtype in ('L', 'F', 'R', 'B'):
                chunks.append(f'${name}')
            else:
                chunks.append(f""" '"' ||  ${name} || '::{dtype}"' """)
        return "'[' || " + " ||', '||".join(chunks) + " || ']' "

    def _local_expression(self, table, name, part=None):
        # Cache only unbound templates within this compilation, never SQL aliases
        # or parameter values. Each pivot repeats its dimension for every measure.
        key = (table.fullname, name, part)
        if key not in self.expression_templates:
            self.expression_templates[key] = local_expression(table, name, part)
        return self.expression_templates[key]

    def formula(self, table, column, curr, alias):
        (formula, select, exists, subqueries), attrs = self.formula_definition(table, column)
        key = (table.fullname, alias, column.name)
        if key not in self.formula_bindings:
            values = _formula_parameters(column.fullname, **attrs)
            self.formula_bindings[key] = self.bindings.child(values, 'f') if values else self.bindings
        bindings = self.formula_bindings[key]
        if column.tag == 'formulaColumn' and formula is not None:
            expression = self._local_expression(table, column.name)
            if self.current_reference is not None and expression is None:
                self.current_reference.opaque = True
            if isinstance(expression, DatePart):
                formula = expression.sql(self.adapter)
            formula = _ENV.sub(lambda m: self.expand_env(m, table, column), formula)
        if select is not None or exists is not None:
            formula = '#default'
            subqueries = {'default': (select, False) if select is not None else (exists, True)}
        # Bind the authored expression before inserting children: their local
        # names already belong to their own scope and must never be remangled.
        bindings.check_sql(formula)
        formula = expand_templates(formula, self.adapter)
        formula = self.expand_many_operations(formula, curr=curr)
        formula = bindings.substitute(self.text_search.expand(formula))
        if self.current_reference is not None:
            self.current_reference.parameters_in(formula, self.adapter.dialect)
        for name, (definition, is_exists) in subqueries.items():
            aggregate = attrs.get('mode') if column.tag == 'subQueryColumn' else None
            query = self.subquery(definition, curr, alias, bindings,
                                  exists=is_exists, aggregate=aggregate,
                                  authored=True, row_alias=f'{table.fullname.replace(".", "_")}_{column.name}_{aggregate}')
            formula = re.sub('#' + re.escape(name) + r'\b', lambda m: query, formula)
        # Legacy discovers formula dependencies locally, resolving against the
        # column owner rather than treating them as fields of the root table.
        formula = _THIS.sub(lambda m: self.get_field_alias(m[1], curr, alias), formula)
        refs = FieldReferences()
        formula = refs.discover(formula)
        formula = _IN_RANGE.sub(self.expand_in_range, formula)
        self._check_macros(formula)

        def resolve(path):
            if path in self._many_columns:
                return self._compile_many_column(alias, bindings, **self._many_columns[path])
            return self.get_field_alias(path, curr, alias)

        refs.resolve(resolve)
        return f'( {refs.substitute(formula, safe=True)} )'

    def dbtable(self, table):
        """The table of the compiling database: a session's own table, whose methods run on it."""
        return self.db.table(table.fullname) if self.db is not None else table.dbtable

    def expand_env(self, match, table, column):
        """Legacy expandEnv: environment key, fallback key, then the env_<name>() table method."""
        name, fallback = match[1], match[2][1:] if match[2] else None
        for key in (name, fallback):
            if key and key in self.snapshot:
                return "'" + _to_text(self.snapshot[key]).replace("'", "''") + "'"
        owner = self._known_table(fallback) if fallback else table
        handler = getattr(self.dbtable(owner), 'env_' + name, None)
        if handler is None:
            raise ValueError(f"{column.fullname}: #ENV({name}) finds no environment key '{name}' "
                             f"and no method env_{name}")
        return handler()

    def expand_bag(self, match, separateCols):
        """Legacy expandBag/expandBagcols: the plain column in the SQL, the Bag built after fetch."""
        field, alias = match[1], match[3]
        if '@' in field:
            macro = '#BAGCOLS' if separateCols else '#BAG'
            raise ValueError(f'{macro} takes a column of the queried table, not the relation path {field}')
        self.cpl.evaluateBagColumns.append(((alias or field).replace('$', ''), separateCols))
        return f'{field} AS {alias}' if alias else field

    def subquery(self, definition, owner, alias, bindings, *, exists=False,
                 aggregate=None, row_alias=None, many_source=None, authored=False, plan_only=False, projected_source=False):
        """getFieldAlias select_* branch: correlated child, same SELECT compiler."""
        from_method = isinstance(definition, str)
        if from_method:
            name = 'subquery_' + definition
            method = getattr(self.dbtable(self.table), name, None)
            if not callable(method):
                raise UnsupportedFeatureError(f'{self.table.fullname}: missing table method {name}()')
            definition = method()
            if not isinstance(definition, Mapping):
                raise ValueError(f'{name} must return a subquery mapping')
            definition = _subquery_definition(definition, f'{self.table.fullname}.{name}')
        if not isinstance(definition, Mapping):
            raise ValueError('A subquery must be a mapping')
        options = deepcopy(dict(definition))
        for old, new in (('excludeDraft', 'exclude_draft'),
                         ('excludeLogicalDeleted', 'exclude_logical_deleted'),
                         ('ignorePartition', 'ignore_partition')):
            if old in options:
                if new in options:
                    raise ValueError(f'Conflicting subquery options: {old}, {new}')
                options[new] = options.pop(old)
        for name, value in [('subtable', '*'), ('addPkeyColumn', False), ('ignoreTableOrderBy', True)]:
            if name in options and (given := options.pop(name)) != value:
                raise UnsupportedFeatureError(
                    f'subquery option {name}={given!r} is not available in this release')
        known = {'table', 'where', 'columns', 'sqlparams', 'cast', 'order_by',
                 'limit', 'offset', 'distinct', 'group_by', 'having', 'bagFields',
                 'exclude_draft', 'exclude_logical_deleted', 'ignore_partition'}
        for name in sorted(options.keys() - known):
            raise UnsupportedFeatureError(f'subquery option {name!r} is not available in this release')
        if exists and 'cast' in options:
            raise UnsupportedFeatureError('Cast applies to scalar subqueries, not EXISTS')
        table = self._known_table(options.pop('table'))
        correlation = options.pop('where')
        if authored:
            bindings.check_sql(correlation)
        # Nested exists() predicates resolve #THIS against their immediate owner.
        # Defer these calls in the child before substituting the outer correlation.
        nested = exists and '.exists' in correlation and '#THIS.' in correlation
        if not nested:
            where = _THIS.sub(lambda m: self.get_field_alias(m[1], owner, alias), correlation)
        cast = options.pop('cast', None)
        child_bindings = bindings.child(options.pop('sqlparams', None), 's')
        child = self.child_context_type()(self.model, table, None, self.adapter, self.snapshot,
                           parent=self, alias_prefix=alias + '_t', bindings=child_bindings)
        if nested:
            where = child.expand_many_operations(correlation)
            where = _THIS.sub(lambda m: self.get_field_alias(m[1], owner, alias), where)
        columns = options.pop('columns', '1' if exists else '*')
        columns = columns if isinstance(columns, str) else ','.join(columns)
        options.setdefault('exclude_draft', False)
        options.setdefault('exclude_logical_deleted', False)
        options.setdefault('ignore_partition', True)
        if projected_source:
            child.projection_paths = {}
        plan = child.select_plan(columns, where=where, **options)
        if self.current_reference is not None:
            outer = tuple(dict.fromkeys(_THIS.findall(correlation)))
            kind = 'exists' if exists else 'source' if plan_only or projected_source else 'scalar'
            self.current_reference.children.append(replace(plan.dependencies, outer_paths=outer, kind=kind))
        if projected_source:
            return plan, child
        if plan_only:
            return plan
        if aggregate not in ('json', 'xml', 'to_json', 'to_xml', 'join') and not exists:
            if len(projection_columns(child.expanded_columns, self.adapter.asTranslator)) != 1:
                raise ValueError('A scalar subquery requires exactly one result column')
        return self.child_expression(plan, child, owner, alias, None if from_method else correlation, columns,
                                     aggregate, exists, row_alias, cast, many_source=many_source,
                                     grouping=options.get('group_by'), ordering=options.get('order_by'))

    def child_context_type(self):
        return type(self)

    def embed_where_parameters(self, where):
        return embed_field_parameters(where, self.bindings.embed_values, self.table)

    def child_expression(self, plan, child, owner, alias, correlation, columns,
                         aggregate, exists, row_alias, cast, *, many_source=None, grouping=None, ordering=None):
        sql = plan.get_sqltext(self.adapter)
        if exists:
            expr = f'EXISTS  ( {sql} ) '
            reusable = bool(self.share_exists and correlation and alias == self.basealias
                            and columns == '1' and reusable_exists(child, plan))
            if reusable or self.adapter.requires_exists_value:
                return self.scalars.register(self, expr, exists=True, reusable=reusable)
            return expr
        if aggregate == 'join':
            return self.adapter.join_sql_subquery(sql, child.basealias + '_rows')
        if aggregate == 'to_json':
            return self.adapter.json_sql_subquery(sql, child.basealias + '_rows', plan.columns)
        if aggregate == 'to_xml':
            return self.adapter.xml_sql_subquery(sql, child.basealias + '_rows', plan.columns)
        if aggregate in ('json', 'xml'):
            if cast:
                raise UnsupportedFeatureError('Cast of a row source is not supported for JSON/XML subQueryColumn')
            return self.adapter.aggregate_sql_subquery(sql, aggregate, row_alias,
                                                       [c.name for c in plan.result_columns])
        return f' CAST( ( {sql} ) AS {cast}) ' if cast else f' ( {sql} ) '

    def _find_relation_alias(self, pathlist, curr, basealias):
        path = ()
        for name in pathlist:
            node = curr.get_node(name)
            if node is None:
                raise ValueError(f'Relation {name} not found')
            path += (node.attr['joiner']['many_relation'],)
            basealias = self._get_relation_alias(node, basealias, path)
            curr = curr[name]
        return basealias, curr

    @staticmethod
    def _is_many(joiner):
        return joiner['mode'] != 'O' and not joiner.get('one_one', False)

    @staticmethod
    def _check_relation_store(label, target, joiner=None):
        """Inline joins and correlated reads run on the same connection as their owner."""
        joiner = joiner or {}
        if joiner.get('storefield') is False:
            return  # Explicit root-store override, including a nonlocal package default.
        store = joiner.get('_storename', target.pkg.attributes.get('storename'))
        if joiner.get('storefield') or store not in (None, '_main_db'):
            raise UnsupportedFeatureError(f'{label}: SQL joins cannot switch database stores')

    def _sql_column(self, table, name):
        # Equivalent to legacy sqlnamemapper lookup, directly on the hierarchy.
        # In particular an absent physical target remains a KeyError.
        column = table.columns.get(name)
        if column is None:
            raise KeyError(name)
        return self.adapter.adaptSqlName(column.sqlname)

    def _join_source_column(self, table, name, alias):
        self._remember_field(table, alias, name)
        return self._sql_column(table, name)

    def _allocate_alias(self, key):
        alias = f'{self.alias_prefix}{len(self.aliases)}'
        self.aliases[key] = alias
        return alias

    def _get_relation_alias(self, node, basealias, path):
        """Keep the legacy traversal key separate from the owner of the ON."""
        joiner = node.attr['joiner']
        if self._is_many(joiner):
            raise UnsupportedFeatureError(
                f'{node.label}: a path through the many relation {node.label} is not available in this release')
        edge = (joiner['mode'], joiner['many_relation'])
        if edge in self._pending_edges:
            raise UnsupportedFeatureError(f'Cyclic JOIN condition at {node.label}')
        # A dependency already bound inside a joined table is visible to
        # subsequent projections too, even via the full path from the root.
        if (basealias, edge) in self._nested_edges:
            return self._nested_edges[basealias, edge]
        key = ('relation', basealias, joiner['mode'], path)
        if key in self.aliases:
            return self.aliases[key]
        alias = self._allocate_alias(key)
        if self._join_sink is not self.cpl.joins:
            self._nested_edges[basealias, edge] = alias
        target, origin = ((joiner['one_relation'], joiner['many_relation'])
                          if joiner['mode'] == 'O' else
                          (joiner['many_relation'], joiner['one_relation']))
        target_table, from_table = self.model.table(target), self.model.table(origin)
        self._check_relation_store(node.label, target_table, joiner)
        target_column, from_column = target.split('.')[-1], origin.split('.')[-1]
        pairs = []
        target_sqlcolumn = None
        from_sqlcolumn = (self._join_source_column(from_table, from_column, basealias)
                          if not joiner.get('virtual') else None)
        if from_sqlcolumn:
            pairs.append((from_sqlcolumn, self._sql_column(target_table, target_column)))
        elif from_column in from_table.composites:
            from_columns = from_table.composites[from_column].attributes['columns']
            target_columns = target_table.column(target_column).attributes.get('columns')
            if not target_columns:
                raise ValueError('Relation with multikey works only with compositeColumns')
            pairs = list(zip(
                (self._join_source_column(from_table, c, basealias) for c in from_columns.split(',')),
                (self._sql_column(target_table, c) for c in target_columns.split(','))))
        else:
            target_sqlcolumn = self._sql_column(target_table, target_column)
        quote = self.adapter.adaptSqlName
        adapted_alias, adapted_base = quote(alias), quote(basealias)
        # Native joiners include absent keys with None. Never mutate the shared joiner.
        condition = model_join_condition(joiner)
        children = []
        if condition or not pairs:
            computed = None if condition else from_table.virtual_columns.get(from_column)
            if not condition:
                condition = f'(${from_column})={adapted_alias}.{target_sqlcolumn}'
            self._pending_edges.add(edge)
            try:
                condition = self._resolve_join_condition(condition, from_table, basealias,
                                                         node.label, target_table, alias, children)
            finally:
                self._pending_edges.remove(edge)
            if (basealias != self.basealias and from_table.pkeys
                    and not self._requires_owner(from_table, basealias, condition, computed)):
                pk = self.field(from_table, basealias, from_table.pkeys[0])
                condition = f'{pk} IS NOT NULL AND ({condition})'
            condition = self.adapter.join_predicate(condition)
        elif joiner.get('case_insensitive') == 'Y':
            condition = ' AND '.join(
                f'lower({adapted_alias}.{right}) = lower({adapted_base}.{left})'
                for left, right in pairs)
        else:
            condition = ' AND '.join(f'({adapted_base}.{left})={adapted_alias}.{right}'
                                     for left, right in pairs)
        source = f'{self.sql_fullname(target_table)} AS {adapted_alias}'
        if children:
            source = '(' + ' '.join([source, *children]) + ')'
        self._join_sink.append(f'LEFT JOIN {source} ON ({condition})')
        return alias

    def _resolve_join_condition(self, condition, owner, alias, edge, target, target_alias, children):
        """Resolve local fields and relation paths before leaving the owner scope."""
        self.bindings.check_sql(condition)
        self._check_macros(condition)
        curr = owner.relations
        condition = self.expand_many_operations(condition, curr=curr)
        refs = FieldReferences()
        condition = refs.discover(self.bindings.substitute(condition))

        def resolve(path):
            many = self._many_columns.get(path)
            route = many['path'] if many else path
            if route.startswith(edge + '.'):
                # Joins reached from the target belong to the right operand.
                # Those reached from the owner must precede the current JOIN.
                previous = self._join_sink
                self._join_sink = children
                try:
                    tail = route[len(edge) + 1:]
                    if many:
                        options = dict(many, curr=target.relations, path=tail)
                        return self._compile_many_column(target_alias, self.bindings, **options)
                    return self.get_field_alias(tail, target.relations, target_alias)
                finally:
                    self._join_sink = previous
            if many:
                return self._compile_many_column(alias, self.bindings, **many)
            return self.get_field_alias(path, curr, alias)

        refs.resolve(resolve)
        condition = refs.substitute(condition)
        return condition

    def _requires_owner(self, owner, alias, condition, computed):
        """Recognize strict comparisons that already reject a missing owner."""
        if computed is not None:
            # A scalar field lookup correlated by equality returns NULL when
            # no child matches. COUNT or COALESCE can still return a value.
            select = computed.attributes.get('select')
            if not isinstance(select, Mapping) or not re.fullmatch(r'\$\w+', str(select.get('columns'))):
                return False
            key = re.fullmatch(r'\$\w+\s*=\s*#THIS\.(\w+)', select['where'])
            return bool(key and key[1] in owner.columns)
        base = re.escape(self.adapter.adaptSqlName(alias))
        comparison = rf'{base}\."\w+"\s*[=<>]+\s*(?:"\w+"\."\w+"|:\w+|\d+)'
        return bool(re.fullmatch(rf'{comparison}(?:\s+AND\s+{comparison})*', condition, re.I))

    def _dispatch_many_operation(self, relation, operation, arguments, **context):
        """Resolve scalar calls in the child scope, then dispatch other operations by name."""
        if operation in SCALAR_AGGREGATES:
            expression = scalar_aggregate(operation, arguments)
            default = (measure_name(context['path'], arguments[0] if arguments else '', operation)
                       if context['projection'] else None)
            return self._defer_many(relation, context['curr'], context['path'],
                                    expression=expression, default=default)
        handler = getattr(self, f'many_{operation}', None)
        if handler is None:
            label = getattr(relation, 'label', None) or relation.name
            raise UnsupportedFeatureError(
                f'{label}.{operation}(...): many_{operation} is not available in this release')
        return handler(relation, arguments, **context)

    def _many_path(self, origin, path):
        return origin, path.split('.')

    def _named_choice(self, curr, name):
        node = self._virtual_relation(curr, name)
        if node is not None and (node.attributes.get('limit') == 1 or node.attributes.get('one_one')):
            return node
        return None

    def _named_choices(self, expression, origin):
        """Expand only the current scope. Child arguments resolve in their own SELECT."""
        if '@' not in expression:
            return expression
        first = _MANY_CALL.search(expression)
        stop = first.end() if first else len(expression)
        for match in re.finditer(r'(?<![.\w])(?:@\w+\.)+', expression[:stop]):
            curr = origin
            end = match.start()
            for name in match[0][:-1].split('.'):
                end += len(name) + 1
                if self._named_choice(curr, name) is not None:
                    if not expression.startswith('@(', end):
                        return expression[:end] + '@().' + expression[end:]
                    break
                if end == match.end():
                    break
                edge = curr.get_node(name)
                if edge is None or self._is_many(edge.attr['joiner']):
                    break
                curr = curr[name]
        return expression

    def expand_many_operations(self, expression, *, curr=None, projection=False):
        """Recognize relation.operation(arguments) before legacy field discovery.

        Boundaries accept nested parentheses; the legacy split handles commas.
        Aggregated SQL is resolved later with formula references, so its fields
        and parameter manglers never pass through the outer discovery again.
        """
        if not expression:
            return expression
        origin = self.table.relations if curr is None else curr
        expression = self._named_choices(expression, origin)
        for match in _MANY_CALL.finditer(expression):
            if match['direct']:
                raise ValueError('A row selector requires a relation: @relation.@(...).field')
            curr, segments = self._many_path(origin, match[1])
            node = None
            for index, name in enumerate(segments):
                node = curr.get_node(name)
                if node is None:
                    node = self._virtual_relation(curr, name)
                    if node is None:
                        break
                    many = True
                else:
                    many = self._is_many(node.attr['joiner'])
                if many and index != len(segments) - 1:
                    raise UnsupportedFeatureError(
                        f'{match[1]}: a path through the many relation {name} is not available in this release')
                if index != len(segments) - 1:
                    curr = curr[name]
            else:
                operation = match[2]
                if not many and (operation in SCALAR_AGGREGATES or operation == 'exists'
                                 or operation in _ROW_CHOICES):
                    raise UnsupportedFeatureError(f'{match[1]}: {operation} requires a relation towards many')
                if many:
                    arguments, end = self._many_arguments(expression, match.end(), match[1])
                    order_by = None
                    if operation in _ROW_CHOICES:
                        choice, end = self._row_path(expression, operation, arguments, end)
                        if self._named_choice(curr, segments[-1]) is not None and not arguments:
                            choice.steps[0] = (None, Selection('', (), operator=''))
                        default = choice_name(match[1], choice) if projection else None
                        expanded = self._defer_many(node, origin, match[1], expression=choice, default=default)
                        return (expression[:match.start()] + expanded
                                + self.expand_many_operations(expression[end:], curr=origin,
                                                              projection=projection))
                    if operation == 'order_by':
                        if len(arguments) != 1:
                            raise ValueError('order_by requires one quoted query ordering')
                        value = arguments[0].strip()
                        if len(value) < 2 or value[0] not in ("'", '"') or value[-1] != value[0]:
                            raise ValueError('order_by requires one quoted query ordering')
                        order_by = value[1:-1].replace(value[0] * 2, value[0])
                        following = re.match(r'\s*\.(\w+)\s*\(', expression[end:])
                        if following is None or following[1] not in _AGGREGATE_CALLS:
                            raise UnsupportedFeatureError('order_by must be followed by aggregate()')
                        arguments, end = self._many_arguments(expression, end + following.end(), match[1])
                        operation = following[1]
                    if operation in _AGGREGATE_CALLS:
                        if projection and (expression[:match.start()].strip() or expression[end:].strip()):
                            raise UnsupportedFeatureError(f'{operation} must be a standalone projection')
                    context = dict(curr=origin, path=match[1], projection=projection)
                    if order_by is not None:
                        context['order_by'] = order_by
                    expanded = self._dispatch_many_operation(node, operation, arguments, **context)
                    return (expression[:match.start()] + expanded
                            + self.expand_many_operations(expression[end:],
                                                          curr=origin, projection=projection))
        return expression

    def _row_path(self, text, operation, args, end):
        """Resolve the lexicographic sort and keep each inverse edge in its own scope."""
        steps = []
        relation = None
        while True:
            spec = selection(operation, args)
            steps.append((relation, spec))
            more = _MANY_CALL.match(text, end + 1) if text.startswith('.', end) else None
            if not more:
                break
            relation, operation = more[1], more[2]
            args, end = self._many_arguments(text, more.end(), relation)
            if operation in SCALAR_AGGREGATES:
                return RowChoice(steps, relation, scalar_aggregate(operation, args)), end
            if operation not in _ROW_CHOICES:
                raise UnsupportedFeatureError(f'Unsupported operation after a row choice: {operation}')
        field = re.match(r'\.((?:@\w+\.)*\w+)\b(?![.(])', text[end:])
        if not field:
            raise ValueError(f'{operation} requires a result field after the call')
        return RowChoice(steps, field[1]), end + field.end()

    @staticmethod
    def _many_arguments(expression, start, path):
        """Use the existing call boundaries and legacy argument splitter."""
        depth = 1
        for boundary in _CALL_BOUNDARIES.finditer(expression, start):
            if boundary[0] == '(':
                depth += 1
            elif boundary[0] == ')':
                depth -= 1
            if depth == 0:
                text = expression[start:boundary.start()]
                args = tuple(split_sql(text)) if text.strip() else ()
                # Legacy split_sql drops a final empty argument.
                if text.rstrip().endswith(','):
                    args += ('',)
                return args, boundary.end()
        raise ValueError(f'{path}: missing closing parenthesis')

    def _choice_edge(self, curr, path):
        *prefix, edge = path.split(".")
        for name in prefix:
            node = curr.get_node(name)
            if node is None or self._is_many(node.attr["joiner"]):
                raise UnsupportedFeatureError(f"Expected a to-one relation before {edge}: {name}")
            curr = curr[name]
        relation = curr.get_node(edge)
        if relation is None:
            relation = self._virtual_relation(curr, edge)
        if relation is None:
            raise ValueError(f"Unknown relation {edge}")
        return relation

    def _chosen_field(self, alias, bindings, relation, curr, path, choice, present=None):
        """Share a single optional row per owner, correlation, filter and ordering."""
        for index, (edge, spec) in enumerate(choice.steps):
            if edge:
                path = edge
                relation = self._choice_edge(curr, edge)
            attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
            projected = attrs.get('query') is not None
            if projected and (index + 1 != len(choice.steps) or choice.aggregate is not None):
                raise UnsupportedFeatureError('Navigate query results through a projected key')
            if (attrs.get('limit') or 0) > 1 or (projected and attrs.get('limit') != 1 and not attrs.get('one_one')):
                from ._limited_relation import collection, select_member
                group = collection(self, alias, bindings, relation, curr, path)
                terminal = index + 1 == len(choice.steps) and choice.aggregate is None
                member = select_member(self, group, spec, present, choice, terminal)
                if isinstance(member, str):
                    return member
                alias, target, pk = member
                curr = target.relations
                present = self.field(target, alias, pk)
                continue
            if projected:
                from ._relation_query import select_query_field
                return select_query_field(self, alias, bindings, relation, curr, path, choice, spec, present)
            owner, base, target, where, _ = self._many_source(
                relation, curr, alias, path, '@', spec.condition
            )
            if not target.pkey:
                raise ValueError(f"Row selection requires a primary key on {target.fullname}")
            keys = target.physical_columns(target.pkey)
            terms = spec.order
            if not terms and attrs.get('order_by'):
                terms = ordering(split_sql(attrs['order_by']))
            direction = terms[0][1] if terms else 'ASC'
            complete = dict(terms)
            for name in keys:
                complete.setdefault('$' + name, direction)
            if present is not None:
                where = (f"({where}) AND " if where else "") + f"{present} IS NOT NULL"
            key = ("choice", base, target.fullname, where, tuple(complete.items()),
                   tuple(bindings.names.items()))
            if key not in self.row_choices:
                order = ", ".join(self.adapter.choice_order(expr, direction)
                                  for expr, direction in complete.items())
                plan = self.subquery(
                    dict(table=target.fullname, columns="1", where=where, order_by=order, limit=1),
                    owner, base, bindings, plan_only=True,
                )
                selected = self._allocate_alias(key)
                quote = self.adapter.adaptSqlName
                plan.columns = f"\x00fields{selected}\x00"
                self.row_fields[selected] = (plan.columns, quote(plan.maintable_as), {})
                self._join_sink.append(
                    self.adapter.choice_join(plan, quote(selected), [self._sql_column(target, k) for k in keys],
                                             physical_table=self.sql_fullname(target))
                )
                self.row_choices[key] = selected, target, keys[0]
            alias, target, pk = self.row_choices[key]
            curr = target.relations
            present = self.field(target, alias, pk)
        name = choice.field
        head, dot, tail = name.partition('.')
        if dot and (nested := self._named_choice(curr, head)) is not None:
            suffix = RowChoice([(None, Selection('', ()))], tail, choice.aggregate)
            result = self._chosen_field(alias, bindings, nested, curr, head, suffix, present)
            choice.column = suffix.column
            choice.origin = suffix.origin
            return result
        if choice.aggregate is not None:
            value = self._compile_many_column(
                alias, bindings, relation=self._choice_edge(curr, name), curr=curr,
                path=name, expression=choice.aggregate,
            )
            return f"(CASE WHEN {present} IS NOT NULL THEN {value} END)"
        value = self.get_field_alias(name, curr, alias)
        choice.column = target.column(name)
        if name in target.virtual_columns:
            return f"(CASE WHEN {present} IS NOT NULL THEN {value} END)"
        return value

    def _remember_field(self, table, alias, name):
        if self.current_reference is not None:
            self.current_reference.fields[FieldUse(table.fullname, alias, name)] = None
        if alias in self.row_fields:
            self.row_fields[alias][2][self.adapter.adaptSqlName(table.columns[name].sqlname)] = None

    def _finish_choices(self, plan):
        # Select only the fields needed by all references, including the next edge.
        for marker, base, fields in self.row_fields.values():
            columns = ", ".join(f"{base}.{name}" for name in fields)
            plan.joins = [join.replace(marker, columns) for join in plan.joins]

    def _defer_many(self, relation, curr, path, *, default=None, **options):
        """Resolve child fields only after the parent has discovered its own fields."""
        owner = self.model.table(curr.tbl_name, pkg=curr.pkg_name)
        token = f'_many_{len(self._many_columns)}'
        while (token in owner.columns or token in owner.virtual_columns or token in self._many_columns
               or token in getattr(self, "exposed", ())):
            token = '_' + token
        # A nested aggregate is compiled in an internal SELECT. The caller
        # can only name the complete expression in the enclosing projection.
        if default is not None and (default is not REQUIRES_ALIAS or self.parent is None):
            self._many_names[token] = default
        self._many_columns[token] = dict(relation=relation, curr=curr, path=path, **options)
        return '$' + token

    def many_exists(self, relation, arguments, *, curr, path, projection=False):
        """A child predicate belongs to the correlated SELECT, including its parameters."""
        if len(arguments) > 1:
            raise ValueError(f'{path}.exists() accepts at most one condition')
        predicate = arguments[0].strip() if arguments else ''
        default = path_name(path) + '_exists' if projection else None
        return self._defer_many(relation, curr, path, expression='1', predicate=predicate, default=default)

    def many_aggregate(self, relation, arguments, *, curr, path, projection=False, order_by=None):
        """Only a projection can expand into several named results."""
        if not projection:
            raise UnsupportedFeatureError('aggregate is supported only in projections')
        columns = []
        for expression, name, aggregate, default, bucket in expand_measures(arguments, path):
            token = self._defer_many(relation, curr, path, expression=expression, bucket=bucket,
                                     aggregate=aggregate, order_by=order_by, default=default)
            # The adapter quotes the logical name, not the SQL spelling of an alias.
            if name and re.fullmatch(r'"(?:[^"]|"")*"', name):
                name = name[1:-1].replace('""', '"')
            columns.append(f'{token} AS {self.adapter.asTranslator(name)}' if name else token)
        return ','.join(columns)

    def _virtual_relation(self, curr, name):
        table = self.model.table(curr.tbl_name, pkg=curr.pkg_name)
        return next((child for child in table.children.values()
                     if child.tag == 'virtualRelation'
                     and child.attributes.get('name') == name.removeprefix('@')), None)

    def _virtual_many_condition(self, attrs, curr, alias):
        """Bind one declaration before combining it with any other level.

        Virtual var_* values are source-row SQL expressions, not DB-API values.
        Allocate their names with the existing mangler, then consume those local
        bindings by expanding the expressions; only actual values remain in params.
        """
        condition = attrs.get('condition')
        if not condition:
            return None
        self.bindings.check_sql(condition)
        values = {key: value for key, value in attrs.items()
                  if key.startswith('var_') and re.search(':' + key + r'\b', condition)}
        bindings = self.bindings.child(values, 'v') if values else self.bindings
        condition = bindings.substitute(condition)
        for key, value in values.items():
            self.bindings.check_sql(value)
            refs = FieldReferences()
            value = refs.discover(value)
            refs.resolve(lambda field: self.get_field_alias(field, curr, alias))
            value = self.bindings.substitute(refs.substitute(value))
            name = bindings.names[key]
            condition = re.sub(':' + name + r'\b', lambda m: f'({value})', condition)
            bindings.params.pop(name, None)
        return condition

    def _many_base_relation(self, relation, curr, alias):
        """Walk derivations to an ordinary many edge or a direct table declaration."""
        conditions = []
        visited = set()
        while getattr(relation, 'tag', None) == 'virtualRelation':
            attrs = relation.attributes
            key = (curr.pkg_name, curr.tbl_name, attrs['name'])
            if key in visited:
                raise ValueError(f'Cyclic virtual relation: {".".join(key)}')
            visited.add(key)
            if (attrs.get('limit') or 0) > 1 and len(visited) > 1:
                raise UnsupportedFeatureError('Cannot flatten a virtual relation over a limited collection')
            if attrs.get('ask'):
                raise UnsupportedFeatureError('Virtual aggregates with ask are not supported')
            if attrs.get('table'):
                condition = attrs.get('condition')
                if not isinstance(condition, str) or not condition.strip():
                    raise ValueError('virtualRelation: table requires a nonempty condition')
            elif not attrs.get('relation'):
                raise UnsupportedFeatureError('Virtual aggregates require a base relation or table')
            condition = self._virtual_many_condition(attrs, curr, alias)
            if condition:
                conditions.append(condition)
            if attrs.get('table'):
                break
            parts = attrs['relation'].split('.')
            if len(parts) > 1:
                alias, curr = self._find_relation_alias(parts[:-1], curr, alias)
            relation = curr.get_node(parts[-1])
            if relation is None:
                relation = self._virtual_relation(curr, parts[-1])
            if relation is None:
                raise ValueError(f'Unknown relation {curr.pkg_name}.{curr.tbl_name}.{parts[-1]}')
        return relation, curr, alias, list(reversed(conditions))

    def _many_joiner_condition(self, relation, operation):
        """Reuse ordinary key correlation; direct tables supply their own condition."""
        joiner = relation.attr['joiner']
        if not self._is_many(joiner):
            raise UnsupportedFeatureError(f'{operation} requires a relation towards many')
        for key in ('join_on', 'cnd', 'between'):
            if joiner.get(key):
                raise UnsupportedFeatureError(
                    f'{relation.label}: {operation} on a relation with {key}= is not available in this release')
        target = self.model.table(joiner['many_relation'])
        self._check_relation_store(relation.label, target, joiner)
        owner = self.model.table(joiner['one_relation'])
        remote = joiner['many_relation'].split('.')[-1]
        local = joiner['one_relation'].split('.')[-1]
        remote_fields = (target.composites[remote].attributes['columns'].split(',')
                         if remote in target.composites else [remote])
        local_fields = (owner.composites[local].attributes['columns'].split(',')
                        if local in owner.composites else [local])
        if len(remote_fields) != len(local_fields):
            raise ValueError('Relation key length mismatch')
        comparisons = []
        for left, right in zip(remote_fields, local_fields):
            left, right = '$' + left, '#THIS.' + right
            if joiner.get('case_insensitive') == 'Y':
                left, right = f'lower({left})', f'lower({right})'
            comparisons.append(f'{left}={right}')
        where = ' AND '.join(comparisons)
        return target, where

    def _many_source(self, relation, curr, alias, path, operation, predicate=None):
        prefix = path.split('.')[:-1]
        if prefix:
            alias, curr = self._find_relation_alias(prefix, curr, alias)
        source = None
        relation, curr, alias, conditions = self._many_base_relation(relation, curr, alias)
        if predicate:
            conditions.append(predicate)
        if getattr(relation, 'tag', None) == 'virtualRelation':
            target = self._known_table(relation.attributes['table'])
            self._check_relation_store(relation.attributes['name'], target)
            where = ' AND '.join(f'({item})' for item in conditions)
        else:
            target, where = self._many_joiner_condition(relation, operation)
            source = ManySource(where, tuple(conditions))
            if conditions:
                where = ' AND '.join(f'({item})' for item in [where, *conditions])
        return curr, alias, target, where, source

    def share_table_measures(self, curr, path):
        return False

    def _compile_many_column(self, alias, bindings, *, relation, curr, path, expression,
                             aggregate=None, order_by=None, predicate=None, bucket=None):
        """Correlate a many edge with its owner, then use the select_* algorithm."""
        if self.current_reference is not None:
            self.current_reference.collection(path, expression, relation, predicate, bucket,
                                              order_by, aggregate, self.adapter.dialect)
        if isinstance(expression, RowChoice):
            return self._chosen_field(alias, bindings, relation, curr, path, expression)
        attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
        condition = predicate
        if bucket is not None:
            # Preserve the grouped plan when a date bucket is an indexable interval.
            if (not attrs and bucket.part in (None, 'YEAR') and bucket.field.startswith('$')
                    and isinstance(bucket.value, int)):
                target = self.model.table(relation.attr['joiner']['many_relation'])
                dimension = self._local_expression(target, bucket.field[1:], bucket.part)
                if isinstance(dimension, DatePart):
                    bucket = replace(bucket, part=dimension.part, field='$' + dimension.field.name)
                    condition = self.adapter.year_range(bucket.field, bucket.value, dimension.field)
            if condition is None:
                from ._limited_relation import collection
                group = collection(self, alias, bindings, relation, curr, path)
                return group.measure(expression, condition=bucket.condition(self.adapter))
        direct_measures = (attrs.get('table') and not attrs.get('limit')
                           and aggregate is None and predicate is None
                           and self.share_table_measures(curr, path))
        if direct_measures or (attrs.get('limit') or 0) > 1 or attrs.get('query') is not None:
            from ._limited_relation import limited_expression
            return limited_expression(self, alias, bindings, relation, curr, path, expression,
                                      aggregate, order_by, predicate)
        exists = predicate is not None
        curr, alias, target, where, source = self._many_source(
            relation, curr, alias, path, 'exists' if exists else 'aggregate', condition)
        options = dict(table=target.fullname, columns=expression, where=where)
        if aggregate in ('join', 'to_json', 'to_xml'):
            if order_by is None and getattr(relation, 'tag', None) == 'virtualRelation':
                order_by = relation.attributes.get('order_by')
            # Row order belongs to the correlated SELECT, not the outer query.
            options['order_by'] = (order_by if order_by is not None else
                                   target.attributes.get('order_by'))
        return self.subquery(options, curr, alias, bindings, exists=exists, aggregate=aggregate, many_source=source)

    @staticmethod
    def _check_macros(expression):
        macro = re.search(r'#[A-Za-z_]\w*', expression or '')
        if macro and macro[0] == '#ENV':
            raise ValueError('#ENV is expanded only in a formulaColumn sql_formula')
        if macro and macro[0] in ('#BAG', '#BAGCOLS'):
            raise ValueError(f'{macro[0]} is expanded only in the query columns')
        if macro:
            raise UnsupportedFeatureError(f'macro {macro[0]} is not available in this release')

    def result_column(self, field, name):
        if field in self._many_columns:
            if 'predicate' in self._many_columns[field]:
                return ResultColumn(name, 'B')
            expression = self._many_columns[field]['expression']
            if isinstance(expression, RowChoice) and expression.column is not None:
                if isinstance(expression.column, ResultColumn):
                    return replace(expression.column, name=name)
                return model_result_column(expression.column, name)
            return ResultColumn(name)
        path = self.references.paths[field]
        column = self.table.column(path)
        from .read_composition import _origin
        return replace(model_result_column(column, name), origin=_origin(self.table, path, ('0',)))

    def projection(self, columns):
        result, metadata = [], []
        names = {field: path_name(path) for field, path in self.references.paths.items() if path.startswith('@')}
        names.update(self._many_names)
        for column in projection_columns(columns, self.adapter.asTranslator, names):
            parts = split_sql(column, ' AS ')
            item = None
            if len(parts) == 2:
                value, name = parts[0].strip(), parts[-1].strip()
                if re.fullmatch(r'"(?:[^"]|"")*"', name):
                    name = name[1:-1].replace('""', '"')
                elif self.projection_paths is not None and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
                    # The outer SELECT of a composition sees the name as the backend stores it.
                    name = self.compiler.output_name(name)
                elif not re.fullmatch(r'[a-z_][a-z_0-9]*', name):
                    name = None
                if name is not None:
                    field = re.fullmatch(r'\$(\w+)', value)
                    if field:
                        item = self.result_column(field[1], name)
                    else:
                        expression = self.references.substitute(value, safe=True)
                        item = ResultColumn(name, expression_dtype(expression, self.adapter.dialect))
                    if field and self.projection_paths is not None:
                        self.projection_paths[name] = self.references.paths.get(field[1])
            if item is not None:
                metadata.append(item)
            else:
                # Partial metadata cannot be matched reliably to cursor positions.
                metadata.append(None)
            # A quoted output name is literal, even when it contains $$ or $field.
            if len(parts) == 2 and parts[1].lstrip().startswith('"'):
                result.append(self.references.substitute(parts[0], safe=True) + ' AS ' + parts[1])
            else:
                result.append(self.references.substitute(column, safe=True))
        if not all(metadata) and any(item and item.encrypted for item in metadata):
            raise ValueError("Name every result column when selecting encrypted fields")
        self.projected_fields = tuple(metadata)
        return ',\n'.join(result), self.projected_fields if all(metadata) else ()

    def select_plan(self, columns='*', where=None, order_by=None, limit=None, offset=None,
                    *, exclude_draft=True, exclude_logical_deleted=True,
                    ignore_partition=False, for_update=False, distinct=False,
                    group_by=None, having=None, bagFields=False, addPkeyColumn=False,
                    count=False) -> SqlCompiledQuery:
        if for_update not in (False, True, 'NOWAIT', 'SKIP LOCKED') or type(for_update) is int:
            raise ValueError('for_update must be True, NOWAIT or SKIP LOCKED')
        for name, value in [('bagFields', bagFields), ('addPkeyColumn', addPkeyColumn)]:
            if type(value) is not bool:
                raise ValueError(f'{name} must be a boolean')
        if distinct is not None and type(distinct) is not bool:
            raise ValueError('distinct must be True, False or None')
        aggregate = bool(distinct or group_by)
        if for_update and aggregate:
            raise UnsupportedFeatureError('for_update is incompatible with distinct or group_by')
        if group_by == '*':
            group_by = None
        # Child SELECTs use ignoreTableOrderBy=True, as in legacy queryCompile.
        if self.model_source and self.parent is None and not aggregate and order_by is None:
            order_by = self.table.attributes.get('order_by')
        if self.model_source and self.table.pkey:
            self.references.paths['pkey'] = self.table.pkey
        columns = columns if isinstance(columns, str) else ','.join(columns)
        columns, restore_names = _protect_output_names(columns)
        # Child WHERE clauses already contain the parent's expanded #THIS references.
        self.bindings.check_sql(columns, where if self.parent is None else None, order_by, group_by, having)
        columns, where, order_by, group_by, having = (
            expand_templates(clause, self.adapter) if clause else clause
            for clause in (columns, where, order_by, group_by, having))
        columns = columns.replace('  ', ' ').replace('\n', '').replace(' as ', ' AS ').replace(' ,', ',')
        if self.parent is None:
            columns = _BAG.sub(lambda m: self.expand_bag(m, False), columns)
            columns = _BAGCOLS.sub(lambda m: self.expand_bag(m, True), columns)
        # Recognize the agreed many-call boundary before split handles columns.
        try:
            selected = split_sql(columns)
        except ValueError:
            # Preserve the existing many-call diagnostic before legacy split.
            self.expand_many_operations(columns)
            raise
        columns = ','.join(self.expand_many_operations(column, projection=True)
                           for column in selected)
        # Legacy SqlQuery includes X fields whenever the read requests a lock.
        columns = self.expand_columns(columns, bagFields=bagFields or for_update)
        if count:
            # Legacy compiledQuery: groups return their keys, DISTINCT retains
            # its projection; only an ordinary query becomes COUNT(*).
            order_by = ''
            if group_by:
                columns = group_by
            elif not distinct:
                columns = 'count(*) AS "gnr_row_count"'
        elif addPkeyColumn and self.table.pkey and not aggregate:
            columns += f',${self.table.pkey} AS "pkey"'
            columns = columns.lstrip(',')
        if not columns:
            raise ValueError('SELECT needs result columns')
        # The legacy expands WHERE macros, adds implicit filters, then embeds
        # field-valued parameters and discovers every clause's references.
        if where:
            # Isolate child predicates before policy parentheses or outer macros can consume them.
            where = self.expand_many_operations(where)
            where = _IN_RANGE.sub(self.expand_in_range, where)
            where = _PERIOD.sub(self.expand_period, where)
            if self.adapter.dialect == 'postgres' and ('#TSQUERY' in where or '#VECQUERY' in where):
                where = self.text_search.predicate(self, where)
                columns = self.text_search.expand(columns)
                order_by = self.text_search.expand(order_by)
        columns, where = self.select_policies(columns, where,
            exclude_draft=exclude_draft, exclude_logical_deleted=exclude_logical_deleted,
            ignore_partition=ignore_partition, aggregate=aggregate or count)
        columns, where, order_by, group_by, having = (
            self.expand_many_operations(clause)
            for clause in (columns, where, order_by, group_by, having))
        for clause in (columns, where, order_by, group_by, having):
            self._check_macros(clause)
        self.expanded_columns = restore_names(columns) if restore_names else columns
        columns = self.references.discover(columns)
        if restore_names:
            columns = restore_names(columns)
        if where:
            where, consumed = self.embed_where_parameters(where)
            where = self.expand_many_operations(where)
            self.consumed_inputs.update(consumed & self.input_origins)
            where = self.references.discover(where)
        order_by = self.references.discover(order_by) if order_by else None
        group_by = self.references.discover(group_by) if group_by else None
        having = self.references.discover(having) if having else None
        for column in split_sql(columns):
            parts = split_sql(column, ' AS ')
            if len(parts) > 1:
                value, alias = parts[0], ' AS '.join(parts[1:])
                self.cpl.aliasDict[self.adapter.asTranslator(alias.strip())] = value.strip()
        columns = self.bindings.substitute(columns)
        where = self.bindings.substitute(where) if where else where
        order_by = self.bindings.substitute(order_by) if order_by else order_by
        group_by = self.bindings.substitute(group_by) if group_by else group_by
        having = self.bindings.substitute(having) if having else having
        self.cpl.dependencies = collect(self, columns, where, group_by, having, order_by,
                                        limit, offset, distinct, for_update)
        self.cpl.columns, self.cpl.result_columns = self.projection(columns)
        self.cpl.where = self.references.substitute(where) if where else ''
        self.cpl.order_by = self.references.substitute(order_by) if order_by else ''
        self.cpl.group_by = self.references.substitute(group_by) if group_by else ''
        self.cpl.having = self.references.substitute(having) if having else ''
        self.cpl.distinct = 'DISTINCT ' if distinct else ''
        self.cpl.for_update = for_update
        if for_update and self.table.columns:
            names = (self.table.physical_columns(self.table.pkey)
                     if self.table.pkey else tuple(self.table.columns))
            self.cpl.lock_column = self.adapter.adaptSqlName(self.table.columns[names[0]].sqlname)
        self.cpl.limit, self.cpl.offset = limit, offset
        for measures in self.collection_registry.values():
            measures.render(self, self.cpl)
        for clause in (self.cpl.columns, self.cpl.where, self.cpl.order_by,
                       self.cpl.group_by, self.cpl.having, *self.cpl.joins):
            for match in parameter_matches(clause, self.adapter.dialect):
                parameter = match['parameter']
                if not parameter.startswith('env_'):
                    continue
                name = parameter[4:]
                if parameter not in self.params:
                    self.environment_keys.add(name)
                    self.params[parameter] = self.snapshot.get(name)
                if parameter in self.input_origins:
                    self.consumed_inputs.add(parameter)
        self.cpl.params = self.params
        self.cpl.environment_keys = tuple(sorted(self.environment_keys))
        self.cpl.input_parameters = tuple(sorted(self.consumed_inputs))
        self.cpl.local_parameters = tuple(sorted(self.bindings.state['generated']))
        reuse_projected_order(self.cpl, self.bindings)
        self._finish_choices(self.cpl)
        self.finalize_subqueries(self.cpl)
        return self.cpl

    def finalize_subqueries(self, plan):
        if self.scalars.expressions:
            self.scalars.render(self, plan)

    def star_columns(self, *, bagFields):
        """Legacy starColumns: physical fields, then static virtual columns."""
        return (['$' + name for name, col in self.table.columns.items() if bagFields or col.dtype != 'X']
                + ['$' + name for name, col in self.table.virtual_columns.items() if col.attributes.get('static')])

    def expand_columns(self, columns, *, bagFields):
        expanded = []
        for column in split_sql(columns):
            column = column.strip()
            if column == '*':
                expanded.extend(self.star_columns(bagFields=bagFields))
            elif column.startswith('*'):
                raise UnsupportedFeatureError(
                    f'column wildcard {column!r} is not available in this release; use * or explicit columns')
            elif column:
                expanded.append(column)
        return ','.join(expanded)

    # Approved existing PostgreSQL correction: typed comparisons before IS NULL.
    # Share the same four-branch helper with the previous compiler, no scanner.
    expand_in_range = staticmethod(_in_range)

    def expand_period(self, match):
        """Legacy expandPeriod with the existing Toolbox decoder and allocator."""
        from genro_toolbox.dates import parse_period
        field, name = match.groups()
        if name in self.input_origins:
            self.consumed_inputs.add(name)
        if name not in self.bindings.available and name.startswith('env_'):
            key = name[4:]
            self.environment_keys.add(key)
            if key in self.snapshot:
                self.bindings.available[name] = self.snapshot[key]
        if name not in self.bindings.available:
            raise ValueError(f'Missing query parameter: {name}')
        if name not in self.period_parameters:
            if any(key not in self.snapshot for key in ('workdate', 'locale')):
                raise ValueError('#PERIOD requires workdate and locale in the compilation environment')
            self.environment_keys.update(('workdate', 'locale'))
            text = self.bindings.available[name] or ''
            if not isinstance(text, str):
                raise ValueError('#PERIOD requires a string or an empty period')
            start, end = parse_period(text.replace(',', ';'), self.snapshot['workdate'], self.snapshot['locale'])
            lower = ':' + self.bindings.add(name + '_from', start) if start is not None else None
            upper = (lower if end == start else ':' + self.bindings.add(name + '_to', end)) if end is not None else None
            self.period_parameters[name] = lower, upper
        lower, upper = self.period_parameters[name]
        if lower is None and upper is None:
            return ' true '
        if lower == upper:
            return f' {field} = {lower} '
        if lower is not None and upper is not None:
            return f' ({field} BETWEEN {lower} AND {upper}) '
        return f' {field} >= {lower} ' if lower is not None else f' {field} <= {upper} '

    def _known_table(self, name):
        table = self.model.table(name)
        if table is None:
            raise ValueError(f'Unknown package {name.split(".")[0]!r}')
        return table

    def policy_field(self, field, *, allow_alias=False, dtype=None):
        column = self.table.column(field)
        if column is None:
            raise ValueError(f'Unknown column {self.table.fullname}.{field.removeprefix("$")}')
        if column.tag != 'column' or (not allow_alias and field.removeprefix('$') in self.table.virtual_columns):
            raise ValueError(f'{self.table.fullname}: policy field {field!r} must be a physical column')
        if dtype and column.dtype != dtype:
            raise ValueError(f'{self.table.fullname}: draft field must have boolean type')
        return field if field.startswith(('$', '@')) else '$' + field

    def partition_conditions(self, ignore_partition, table=None):
        """Legacy getPartitionCondition, without the ``__allowed_partition`` fallback."""
        if ignore_partition:
            return []
        table = self.table if table is None else table
        field = next((key[len('partition_'):] for key in table.attributes
                      if key.startswith('partition_')), None)
        if field is None:
            return []
        path = table.attributes['partition_' + field]
        current, allowed = f'current_{path}', f'allowed_{path}'
        self.environment_keys.update((current, allowed))
        if self.snapshot.get(current):
            return [f'${field} = :env_{current}']
        if self.snapshot.get(allowed):
            return [f'${field} IS NULL OR ${field} IN :env_{allowed}']
        return []

    def select_policies(self, columns, where, *, exclude_draft,
                        exclude_logical_deleted, ignore_partition, aggregate):
        """Legacy root-only filter order: WHERE, partition, deletion, draft."""
        if type(exclude_draft) is not bool or type(ignore_partition) is not bool:
            raise ValueError('exclude_draft and ignore_partition must be boolean')
        if (exclude_logical_deleted is not True and exclude_logical_deleted is not False
                and exclude_logical_deleted != 'mark'):
            raise ValueError('exclude_logical_deleted must be True, False or mark')
        policies = _parse_row_policies(self.table.attributes)
        conditions = [where] if where else []
        conditions.extend(self.partition_conditions(ignore_partition))
        # Disabled sources can leave archived rows behind when removals are off.
        if self.table.attributes.get('fts_catalog'):
            fields = self.table.attributes['fts_fields']
            conditions.append(' OR '.join(
                f"($source_fkey='{fk}' AND ${fk} IS NOT NULL AND $source_column='{field}' "
                f"AND $document_language='{lang}')" for fk, field, lang in fields
            ) or 'FALSE')
        # A document inherits filters from both its source and any linked parent.
        for fk, target in self.table.attributes.get('fts_links', {}).items():
            source = self.model.table(target)
            rules = _parse_row_policies(source.attributes)
            filters = self.partition_conditions(ignore_partition, source)
            if rules.logical_deletion_field and exclude_logical_deleted is not False:
                filters.append(f"${rules.logical_deletion_field.lstrip('$')} IS NULL")
            if rules.draft_field and exclude_draft:
                filters.append(f"${rules.draft_field.lstrip('$')} IS NOT TRUE")
            if filters:
                checks = [f'@{fk}.{source.pkey} IS NOT NULL']
                checks.extend('(' + expr.replace('$', f'@{fk}.') + ')' for expr in filters)
                conditions.append(f"${fk} IS NULL OR (" + ' AND '.join(checks) + ')')
        if policies.logical_deletion_field:
            field = self.policy_field(policies.logical_deletion_field)
            if exclude_logical_deleted is True:
                conditions.append(f'{field} IS NULL')
            elif exclude_logical_deleted == 'mark' and not aggregate:
                columns += f',{field} AS "_isdeleted"'
        if policies.draft_field and exclude_draft:
            field = self.policy_field(policies.draft_field, dtype='B')
            conditions.append(f'{field} IS NOT TRUE')
        return columns, ' AND '.join(f'({condition})' for condition in conditions)


class QueryCompiler:
    """Compile against the hierarchy with a fresh local context per request."""

    context_class = _TreeContext
    # Composed reads: backend compilers override these where their SQL differs.
    #: The longest output name in bytes that the backend keeps; None means no limit.
    max_name_length: int | None = None

    def __init__(self, model, adapter, *, environment=None, _db=None):
        if not isinstance(model, DbModel):
            raise TypeError('QueryCompiler requires a hierarchical DbModel')
        self.model, self.adapter = model, adapter
        # The database's own currentEnv, or a plain mapping of defaults without one.
        self._db = _db
        self.environment = dict(environment or {})

    def _environment_snapshot(self):
        return self._db.environment_snapshot() if self._db is not None else MappingProxyType(dict(self.environment))

    def _as_current(self):
        """The compiling session is the current one while a plan resolves its formulaColumn_<x>() columns."""
        return self._db._as_current() if self._db is not None else nullcontext()

    def _context(self, table, params=None) -> _TreeContext:
        found = self.model.table(table)
        if found is None:
            raise ValueError(f'Unknown package {table.split(".")[0]!r}')
        return self.context_class(self.model, found, params, self.adapter,
                                  self._environment_snapshot(), db=self._db, compiler=self)

    def compose_select(self, query, options, *, count=False):
        """Compile a query on a query or a set operation; the same algorithm on every backend."""
        # read_composition subclasses _TreeContext, so it imports this module.
        from .read_composition import compile_composition
        return compile_composition(self, query, options, count=count)

    def output_name(self, name):
        """An unquoted output name as the outer SELECT of a composition sees it."""
        return name

    def set_operand(self, sql):
        """One branch of UNION, INTERSECT or EXCEPT; a derived table keeps its ORDER BY and LIMIT."""
        return f'SELECT * FROM ({sql}) AS {self.adapter.adaptSqlName("branch")}'

    @staticmethod
    def _check_options(options):
        if options:
            if 'aggregateRows' in options:
                raise UnsupportedFeatureError('aggregateRows has been removed; use explicit SQL aggregates')
            name = sorted(options)[0]
            raise UnsupportedFeatureError(f'query option {name!r} is not available in this release')

    @staticmethod
    def _public_parameters(plan, names):
        environment = {'env_' + key for key in plan.environment_keys}
        return set(names) - environment - set(plan.local_parameters)

    def selection_parameters(self, plan):
        """Scalar inputs of the unprepared key SELECT used by UPDATE and DELETE."""
        sql = plan.get_sqltext(self.adapter)
        names = (m['parameter'] for m in parameter_matches(sql, self.adapter.dialect))
        public = self._public_parameters(plan, names)
        return ({name for name in public if not isinstance(plan.params.get(name), (tuple, list, set))},
                public - plan.params.keys())

    def compile_plan(self, plan):
        if plan.dialect != self.adapter.dialect:
            raise ValueError('Query plan belongs to a different adapter dialect')
        sql = plan.get_sqltext(self.adapter)
        query = self.adapter.prepare_sql(sql, plan.params, self._environment_snapshot())
        placeholders = self._public_parameters(plan, query.input_parameters)
        used_inputs = placeholders | set(plan.input_parameters)
        values = tuple(sorted(name for name in placeholders
                              if name in query.collection_parameters or (
                                  not isinstance(plan.params.get(name), (tuple, list, set, frozenset))
                                  and self.adapter.parameter_name(name) in query.params)))
        return replace(query, columns=plan.result_columns, environment_keys=plan.environment_keys,
                       dependencies=plan.dependencies,
                       for_update=plan.for_update, lock_table=plan.maintable, lock_column=plan.lock_column,
                       input_parameters=tuple(sorted(used_inputs)), value_parameters=values,
                       missing_parameters=tuple(sorted(placeholders - plan.params.keys())),
                       evaluateBagColumns=tuple(plan.evaluateBagColumns))

    def plan_select(self, table, columns='*', where=None, sqlparams=None, order_by=None,
                    limit=None, offset=None, *, exclude_draft=True,
                    exclude_logical_deleted=True, ignore_partition=False,
                    for_update=False, distinct=False, group_by=None, having=None, bagFields=False, addPkeyColumn=False,
                    **options) -> SqlCompiledQuery:
        """Resolve clauses; SQL assembly and preparation happen in compile_plan."""
        self._check_options(options)
        with self._as_current():
            return self._context(table, sqlparams).select_plan(
                columns, where, order_by, limit, offset, exclude_draft=exclude_draft,
                exclude_logical_deleted=exclude_logical_deleted, ignore_partition=ignore_partition,
                for_update=for_update, distinct=distinct, group_by=group_by, having=having,
                bagFields=bagFields, addPkeyColumn=addPkeyColumn)

    def plan_count(self, table, columns='*', where=None, sqlparams=None, order_by=None,
                   limit=None, offset=None, *, exclude_draft=True,
                   exclude_logical_deleted=True, ignore_partition=False,
                   for_update=False, distinct=False, group_by=None, having=None,
                   bagFields=False, addPkeyColumn=False, **options) -> SqlCompiledQuery:
        """Legacy count branch; grouped/distinct SQL still returns result rows."""
        self._check_options(options)
        with self._as_current():
            return self._context(table, sqlparams).select_plan(
                columns, where, order_by, limit, offset, exclude_draft=exclude_draft,
                exclude_logical_deleted=exclude_logical_deleted, ignore_partition=ignore_partition,
                for_update=for_update, distinct=distinct, group_by=group_by, having=having,
                bagFields=bagFields, addPkeyColumn=addPkeyColumn, count=True)

    def count(self, table, columns='*', where=None, sqlparams=None, order_by=None,
              limit=None, offset=None, **options):
        return self.compile_plan(self.plan_count(table, columns, where, sqlparams, order_by,
                                                 limit, offset, **options))

    def select(self, table, columns='*', where=None, sqlparams=None, order_by=None,
               limit=None, offset=None, *, exclude_draft=True,
               exclude_logical_deleted=True, ignore_partition=False,
               for_update=False, distinct=False, group_by=None, having=None, **options):
        return self.compile_plan(self.plan_select(table, columns, where, sqlparams, order_by,
                                                  limit, offset, exclude_draft=exclude_draft,
                                                  exclude_logical_deleted=exclude_logical_deleted,
                                                  ignore_partition=ignore_partition,
                                                  for_update=for_update, distinct=distinct,
                                                  group_by=group_by, having=having, **options))
