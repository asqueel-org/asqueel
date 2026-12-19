"""Use the existing derived-read compiler for query-backed virtual relations."""
import re

from ._legacy_sql import split_sql
from ._row_choice import ordering, validate_query
from ._sql_parameters import substitute_parameters
from .compiler import _THIS
from .contracts import UnsupportedFeatureError
from .read_composition import _derived_type, _fields, _origins, _Rows, join_projected
from .projected_relations import ColumnOrigin


def _source(ctx, alias, relation, curr, path, inline=None):
    attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
    if attrs.get('ask'):
        raise UnsupportedFeatureError('Virtual aggregates with ask are not supported')
    if inline is not None and attrs.get('query') is not None:
        raise ValueError('This relation already has a query source')
    query = dict(inline if inline is not None else attrs['query'])
    inherited = inline is not None or bool(attrs.get('relation'))
    validate_query(query, inherited=inherited)
    where = query.get('where', '')
    ctx.bindings.check_sql(where)
    if inline is None:
        # A simple owner binding and #THIS.field describe the same correlation.
        def bind(match):
            value = attrs.get(match['parameter'])
            if match['parameter'].startswith('var_') and isinstance(value, str) and re.fullmatch(r'\$\w+', value):
                return '#THIS.' + value[1:]
            return match[0]

        where = substitute_parameters(where, bind, ctx.adapter.dialect)
        where = ctx._virtual_many_condition(dict(attrs, condition=where), curr, alias) or ''
    if inherited:
        if inline is None:
            prefix = path.rpartition('.')[0]
            path = '.'.join(filter(None, (prefix, attrs['relation'])))
            relation = ctx._choice_edge(curr, path)
        if getattr(relation, 'tag', None) == 'virtualRelation' and (relation.attributes.get('limit') or 0) > 1:
            raise UnsupportedFeatureError('Cannot flatten a query over a limited collection')
        curr, alias, target, where, _ = ctx._many_source(relation, curr, alias, path, '@', where)
        query['table'] = target.fullname
    else:
        if '.' in path:
            alias, curr = ctx._find_relation_alias(path.split('.')[:-1], curr, alias)
        target = ctx._known_table(query['table'])
        ctx._check_relation_store(path, target)
    query['where'] = where
    query['columns'] = ','.join(c.strip() for c in split_sql(query['columns'].replace(' as ', ' AS ')))
    return curr, alias, target, query


def _compile(ctx, owner, base, bindings, query):
    inner, child = ctx.subquery(query, owner, base, bindings, projected_source=True)
    fields = _fields(inner, child)
    rows = _Rows('', fields, (), _origins(child, fields, None, base))
    kind = ctx.child_context_type()
    outer = _derived_type(kind)(ctx.model, child.table, None, ctx.adapter, ctx.snapshot,
                                parent=ctx, alias_prefix=base + '_q', bindings=bindings.child(None, 's'))
    outer.set_projection(rows, kind)
    return inner, outer


def _group_keys(query, fields):
    keys = [k.strip() for k in split_sql(query['group_by'])]
    expressions = [split_sql(item, ' AS ')[0].strip() for item in split_sql(query['columns'])]
    for expr in expressions:
        if expr not in keys and not re.fullmatch(r'(?:SUM|COUNT|AVG|MIN|MAX)\s*\(.+\)', expr, re.I | re.S):
            raise ValueError(f'Group projection must be a group key or aggregate: {expr}')
    names = dict(zip(expressions, fields, strict=True))
    if not all(key in names for key in keys):
        raise ValueError('Project every group_by key in the relation query')
    return [names[key].name for key in keys]


def _tie_breakers(query, target, fields):
    # A group is identified by its keys. An arbitrary physical row id would
    # either split the group or make the SQL invalid.
    if query.get('group_by'):
        return _group_keys(query, fields)
    projected = {f.source: f.name for f in fields}
    if not target.pkeys or not all(f'{target.fullname}.{k}' in projected for k in target.pkeys):
        raise ValueError('Project the primary key or use group_by in the relation query')
    return [projected[f'{target.fullname}.{k}'] for k in target.pkeys]


def _owner_source(ctx, owner, base):
    table = ctx.model.table(owner.tbl_name, pkg=owner.pkg_name)
    source = ctx.sql_fullname(table)
    if base == ctx.basealias and not ctx.model_source:
        # Multiple UNION ALL rows can expose the same key. Rank once for
        # that physical owner, using the names visible in the derived scope.
        quote = ctx.adapter.adaptSqlName
        cols = ', '.join(f'{ctx._sql_column(table, name)} AS {quote(label)}'
                         for name, label in ctx.root_fields.items() if name in table.columns)
        source = f'(SELECT {cols} FROM {source})'
    keys = [ctx.field(table, base, k) for k in table.pkeys]
    return source, base, keys


def select_query_field(ctx, alias, bindings, relation, curr, path, choice, spec, present):
    attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
    owner, base, target, query = _source(ctx, alias, relation, curr, path, spec.query)
    order = spec.order
    if not order and attrs.get('order_by'):
        order = ordering(split_sql(attrs['order_by']))
    condition = spec.condition
    if spec.query is None and attrs.get('condition'):
        extra = ctx._virtual_many_condition(attrs, curr, alias)
        condition = f'({extra}) AND ({condition})' if condition else extra
    if condition:
        condition = _THIS.sub(lambda m: ctx.get_field_alias(m[1], curr, alias), condition)
    key = ('query_choice', base, tuple(sorted(query.items())), order, condition, present,
           tuple(bindings.names.items()))
    quote = ctx.adapter.adaptSqlName
    if key not in ctx.row_choices:
        if present is not None:
            query['where'] = f"({query['where']}) AND {present} IS NOT NULL"
        inner, derived = _compile(ctx, owner, base, bindings, query)
        terms = dict(order)
        for name in _tie_breakers(query, target, derived.inner_rows.fields):
            terms.setdefault('$' + name, 'ASC')
        sort = ', '.join(ctx.adapter.choice_order(expr, direction) for expr, direction in terms.items())
        outer = derived.select_plan('*', where=condition, order_by=sort, limit=1)
        selected = ctx._allocate_alias(key)
        join = ctx.adapter.query_choice_join(inner, outer, quote(selected),
                                             lambda: _owner_source(ctx, owner, base))
        ctx._join_sink.append(join)
        ctx.row_choices[key] = selected, derived
    selected, derived = ctx.row_choices[key]
    name = choice.field
    if not name.startswith('@'):
        if name not in derived.exposed:
            raise ValueError(f'Column {name} is not exposed by the relation query')
        choice.column = derived.exposed[name]
        origin = derived.inner_rows.origins[0][derived.slots[name]]
        if origin is not None:
            choice.origin = ColumnOrigin(origin.source, (selected, *origin.scope))
        return f'{quote(selected)}.{quote(name)}'
    head, _, tail = name[1:].partition('.')
    edge = derived._relation(head)
    target, joined = join_projected(ctx, selected, derived.inner_rows.fields, derived.slots[head], edge)
    choice.column = target.column(tail)
    return ctx.get_field_alias(tail, target.relations, joined)
