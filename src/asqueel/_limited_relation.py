"""Per-owner top N. Selection and consumption have separate SELECT scopes."""
from dataclasses import dataclass, field, replace

from ._dependencies import ReferenceBuilder

from ._legacy_sql import projection_columns, split_sql
from ._relation_query import _compile, _owner_source, _source, _tie_breakers
from ._row_choice import ordering
from .compiler import _THIS
from .projected_relations import ColumnOrigin
from .read_composition import join_projected
from .sql_compiled_query import SqlCompiledQuery


def _order(ctx, attrs, keys):
    terms = dict(ordering(split_sql(attrs['order_by']))) if attrs.get('order_by') else {}
    direction = next(iter(terms.values()), 'ASC')
    if not keys:
        raise ValueError('A limited collection requires a primary key or projected group keys')
    for key in keys:
        terms.setdefault('$' + key, direction)
    return ', '.join(ctx.adapter.choice_order(expr, direction) for expr, direction in terms.items())


def limited_source(ctx, alias, bindings, relation, curr, path):
    attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
    kind = ctx.child_context_type()
    projected = query = direct_options = None
    if attrs.get('query') is not None:
        owner, base, target, query = _source(ctx, alias, relation, curr, path)
        projected, rows = _compile(ctx, owner, base, bindings, query)
        keys = _tie_breakers(query, target, rows.inner_rows.fields) if attrs.get('limit') or query.get('group_by') else ()
        sort = _order(ctx, attrs, keys) if attrs.get('limit') else attrs.get('order_by')
        condition = ctx._virtual_many_condition(attrs, owner, base)
        if condition:
            condition = _THIS.sub(lambda m: ctx.get_field_alias(m[1], owner, base), condition)
        source = rows.select_plan('*', where=condition, order_by=sort if attrs.get('limit') else None,
                                  limit=attrs.get('limit'))
        source.maintable = f'({projected.get_sqltext(ctx.adapter)})'
        consumer = type(rows)(ctx.model, target, None, ctx.adapter, ctx.snapshot, parent=ctx,
                              alias_prefix=base + '_n', bindings=bindings.child(None, 's'))
        consumer.set_projection(rows.inner_rows, kind)
    else:
        owner, base, target, where, _ = ctx._many_source(relation, curr, alias, path, 'aggregate')
        sort = _order(ctx, attrs, target.pkeys) if attrs.get('limit') else None
        direct_options = dict(table=target.fullname, where=where, order_by=sort, limit=attrs.get('limit'))
        source = ctx.subquery(dict(direct_options, columns='1'), owner, base, bindings, plan_only=True)
        source.columns = ctx.adapter.adaptSqlName(source.maintable_as) + '.*'
        consumer = kind(ctx.model, target, None, ctx.adapter, ctx.snapshot, parent=ctx,
                        alias_prefix=base + '_n', bindings=bindings.child(None, 's'))
    return Collection(owner=owner, base=base, source=source, consumer=consumer, sort=sort,
                      projected=projected, query=query, direct_options=direct_options, bindings=bindings)


@dataclass
class Collection:
    """One bounded or projected source in this SELECT, with independent consumers."""
    owner: object
    base: str
    source: SqlCompiledQuery
    consumer: object
    sort: str | None
    projected: SqlCompiledQuery | None
    query: dict | None
    direct_options: dict | None
    bindings: object
    dependencies: ReferenceBuilder | None = None
    alias: str = ''
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)
    serializers: dict = field(default_factory=dict)

    @property
    def marker(self):
        return f'\x00limited{self.alias}\x00'

    def value(self, expression):
        name = self.inputs.setdefault(expression, f'v{len(self.inputs)}')
        quote = self.consumer.adapter.adaptSqlName
        return f'{quote(self.consumer.basealias)}.{quote(name)}'

    def output_name(self, expression):
        return self.outputs.setdefault(expression, f'm{len(self.outputs)}')

    def output(self, expression):
        name = self.output_name(expression)
        quote = self.consumer.adapter.adaptSqlName
        return f'{quote(self.alias)}.{quote(name)}'

    def measure(self, expression, condition=None):
        # The scalar grammar produces exactly one top-level aggregate call.
        function, arg = expression[:-1].split('(', 1)
        distinct = arg.startswith('DISTINCT ')
        arg = arg.removeprefix('DISTINCT ')
        if condition:
            item = '1' if arg == '*' else arg
            arg = f'CASE WHEN {condition} THEN {item} END'
        value = '*' if arg == '*' else self.value(arg)
        ref = self.output(f"{function}({'DISTINCT ' if distinct else ''}{value})")
        return f'COALESCE({ref}, 0)' if function == 'COUNT' else ref

    def exists(self, ctx, predicate):
        if predicate:
            test = self.value(f'CASE WHEN {predicate} THEN 1 END')
            count = f'COALESCE({self.output(f"COUNT({test})")}, 0)'
        else:
            count = self.measure('COUNT(*)')
        return ctx.scalars.register(ctx, f'({count} > 0)', exists=True)

    def rank(self, order, condition=''):
        terms = []
        if condition:
            terms.append(f'CASE WHEN {condition} THEN 0 ELSE 1 END')
        if order:
            terms.append(order)
        sort = 'ORDER BY ' + ', '.join(terms) if terms else ''
        rank = self.value(f'ROW_NUMBER() OVER (\x00partition\x00{sort})')
        if condition:
            flag = self.value(f'CASE WHEN {condition} THEN 1 END')
            return f'{rank}=1 AND {flag}=1'
        return f'{rank}=1'

    def winner(self, test, name):
        return self.consumer.adapter.picked_value(test, self.value('$' + name))

    def pick(self, test, name):
        return self.output(self.winner(test, name))

    def json(self, ctx, expression, order_by):
        key = expression, order_by
        if key not in self.serializers:
            token = ctx.scalars.register(ctx, self.marker, reusable=False)
            self.serializers[key] = token
        return self.serializers[key]

    def render(self, ctx, plan):
        adapter = ctx.adapter
        quote = adapter.adaptSqlName
        if not self.outputs and len(self.serializers) == 1 and self.direct_options is not None:
            (expression, order), token = next(iter(self.serializers.items()))
            if not order:
                # A sole serializer can project directly from the ordered top N.
                ctx.scalars.expressions[token] = ctx.subquery(dict(self.direct_options, columns=expression),
                                                              self.owner, self.base, self.bindings, aggregate='to_json')
                plan.joins = [j for j in plan.joins if j != self.marker]
                return

        windows = {}
        for (expression, order), token in self.serializers.items():
            columns = self.consumer.expand_columns(expression, bagFields=False)
            fields = []
            for item in projection_columns(columns, adapter.asTranslator):
                expr, label = split_sql(item, ' AS ')
                fields.append((label.strip().strip('"').replace('""', '"'), self.value(expr.strip())))
            sort = order or self.sort
            position = self.value(f'ROW_NUMBER() OVER (\x00partition\x00ORDER BY {sort})') if sort else None
            ref = self.output(adapter.collection_json(fields, position, windows))
            ctx.scalars.expressions[token] = adapter.collection_json_default(ref)

        columns = ', '.join(f'{expr} AS {name}' for expr, name in self.inputs.items())
        rows = self.consumer.select_plan(columns or '1 AS v0', exclude_draft=False,
                                         exclude_logical_deleted=False, ignore_partition=True)
        outer = SqlCompiledQuery('', maintable_as=rows.maintable_as, dialect=adapter.dialect)
        outer.columns = ', '.join(f'{expr} AS {quote(name)}' for expr, name in self.outputs.items())
        join = adapter.collection_join(self.source, rows, outer, quote(self.alias),
                                       lambda: _owner_source(ctx, self.owner, self.base), self.projected,
                                       self.consumer.table, windows)
        plan.joins = [item.replace(self.marker, join) for item in plan.joins]


def collection(ctx, alias, bindings, relation, curr, path):
    key = ('collection', alias, path, tuple(bindings.names.items()))
    if key not in ctx.collection_registry:
        previous = ctx.current_reference
        ctx.current_reference = source = ReferenceBuilder()
        try:
            group = limited_source(ctx, alias, bindings, relation, curr, path)
        finally:
            ctx.current_reference = previous
        group.dependencies = source
        group.alias = ctx._allocate_alias(key)
        ctx.collection_registry[key] = group
        ctx._join_sink.append(group.marker)
    group = ctx.collection_registry[key]
    if ctx.current_reference is not None:
        ctx.current_reference.include(group.dependencies)
    return group


def limited_expression(ctx, alias, bindings, relation, curr, path, expression, aggregate, order_by, predicate):
    if aggregate in (None, 'to_json'):
        group = collection(ctx, alias, bindings, relation, curr, path)
        if predicate is not None:
            predicate = _THIS.sub(lambda m: ctx.get_field_alias(m[1], group.owner, group.base), predicate)
            return group.exists(ctx, predicate)
        if aggregate:
            return group.json(ctx, expression, order_by)
        return group.measure(expression)

    group = limited_source(ctx, alias, bindings, relation, curr, path)
    outer = group.consumer.select_plan(expression, order_by=order_by or group.sort, exclude_draft=False,
                                       exclude_logical_deleted=False, ignore_partition=True)
    outer.maintable = f'({group.source.get_sqltext(ctx.adapter)})'
    return ctx.child_expression(outer, group.consumer, group.owner, group.base, None, expression,
                                aggregate, False, None, None)


def select_member(ctx, group, spec, present, choice, terminal):
    target = group.consumer.table
    order = dict(spec.order)
    if not order and group.sort:
        sort = group.sort
    else:
        keys = _tie_breakers(group.query, target, group.consumer.inner_rows.fields) if group.query else target.pkeys
        direction = 'ASC' if group.query else next(iter(order.values()), 'ASC')
        for key in keys:
            order.setdefault('$' + key, direction)
        sort = ', '.join(ctx.adapter.choice_order(expr, d) for expr, d in order.items())
    condition = _THIS.sub(lambda m: ctx.get_field_alias(m[1], group.owner, group.base), spec.condition or '')
    if present:
        condition = (f'({condition}) AND ' if condition else '') + f'{present} IS NOT NULL'
    test = group.rank(sort, condition)
    key = ('member', group.alias, test)
    if group.query:
        return projected_member(ctx, group, test, choice)
    if terminal and choice.field in target.columns:
        column = target.columns[choice.field]
        if ctx.adapter.can_pick_member(column):
            choice.column = column
            return group.pick(test, choice.field)
    if key not in ctx.aliases:
        alias = ctx._allocate_alias(key)
        quote = ctx.adapter.adaptSqlName
        tests = [f'{quote(alias)}.{ctx._sql_column(target, k)} = {group.pick(test, k)}' for k in target.pkeys]
        ctx._join_sink.append(f'LEFT JOIN {ctx.sql_fullname(target)} AS {quote(alias)} ON ' + ' AND '.join(tests))
    return ctx.aliases[key], target, target.pkeys[0]


def projected_member(ctx, group, test, choice):
    derived = group.consumer
    name = choice.field
    if not name.startswith('@'):
        if name not in derived.exposed:
            raise ValueError(f'Column {name} is not exposed by the relation query')
        choice.column = derived.exposed[name]
        origin = derived.inner_rows.origins[0][derived.slots[name]]
        if origin is not None:
            choice.origin = ColumnOrigin(origin.source, (group.alias, test, *origin.scope))
        return group.pick(test, name)
    head, _, tail = name[1:].partition('.')
    edge = derived._relation(head)
    fields = list(derived.inner_rows.fields)
    for slot in edge.local_slots:
        f = fields[slot]
        fields[slot] = replace(f, name=group.output_name(group.winner(test, f.name)))
    target, joined = join_projected(ctx, group.alias, fields, derived.slots[head], edge, scope=test)
    choice.column = target.column(tail)
    return ctx.get_field_alias(tail, target.relations, joined)
