"""Primary-key record reads and GenroPy-compatible lazy relation nodes."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from genro_bag import Bag, BagResolver

from .contracts import UnsupportedFeatureError
from .write_compiler import toTypedJSON
from .record_join import RecordJoin, check_paths, extra_filter, filter_paths, join_key, literal

if TYPE_CHECKING:
    from .application_table import SqlTable

_Authorize = Callable[['SqlTable', str | None], bool]
_Setting = bool | str | None
_Store = str | Literal[False] | None


def _check_store(db, store):
    """No named store can be routed yet. Never reinterpret one as a channel."""
    db._check_store()
    if store is not None and store is not False and store != '_main_db':
        raise UnsupportedFeatureError(f'Record storename={store!r}: database stores are not available')
    if store is not None and getattr(db, '_routed', db)._target not in ('main', '_main_connection'):
        raise UnsupportedFeatureError('Cannot read the root store on a different connection target')


def _relation_store(join, target, inherited):
    if join.get('storefield') is False:
        return False
    fixed = join.get('_storename')
    if fixed is not None:
        return fixed
    package_store = target.model.pkg.attributes.get('storename')
    return package_store if package_store is not None else inherited


def _composite_value(record, members):
    values = [record[name] for name in members]
    return None if any(v is None for v in values) else toTypedJSON(values)


def _bind_composites(table, bag):
    """Keep packed keys and their physical fields coherent, including shared members."""
    groups = {name: table.model.physical_columns(name) for name in table.model.composites}
    if not groups:
        return

    def refresh():
        for name, members in groups.items():
            bag.get_node(name).set_value(_composite_value(bag, members), trigger=False)

    def changed(node, info, evt):
        if evt == 'upd_attrs':
            return
        if node.label in groups:
            members = groups[node.label]
            try:
                values = ([None] * len(members) if node.value is None else
                          table.db.write_compiler.key_values(table.model, node.value, field=node.label))
            except (TypeError, ValueError):
                node.set_value(info['oldvalue'], trigger=False)
                raise
            for name, value in zip(members, values):
                bag.get_node(name).set_value(value, trigger=False)
        refresh()

    for name in groups:
        bag.set_item(name, None)
    refresh()
    for name in set(groups).union(*groups.values()):
        bag.get_node(name).subscribe('record_composites', changed)


class RecordBag(Bag):
    """Serialize relation metadata without exporting server-side callbacks."""

    def for_wire(self):
        """Return a plain Bag for embedding in an application response."""
        # Native genro-bag codecs otherwise add a second, generic resolver.
        result = Bag()
        for node in self:
            value = node.get_value(static=True)
            if isinstance(node.resolver, _Resolver):
                value = None
            elif node.resolver is not None:
                value = deepcopy(node.resolver)
            elif isinstance(value, RecordBag):
                value = value.for_wire()
            elif isinstance(value, Bag):
                value = value.deepcopy()
            result.set_item([node.label], value, _attributes=dict(node.attr), _remove_null_attributes=False)
        return result

    def to_xml(self, *args, **kwargs):
        return self.for_wire().to_xml(*args, **kwargs)

    def to_json(self, *args, **kwargs):
        return self.for_wire().to_json(*args, **kwargs)

    def to_tytx(self, *args, **kwargs):
        return self.for_wire().to_tytx(*args, **kwargs)


class _Resolver(BagResolver):
    """Keep execution state separate from mutable, serializable node attributes."""

    def __init__(self, load):
        super().__init__(cache_time=0, read_only=True)
        self._read = load

    def load(self):
        return self._read()


class _RelationResolver(_Resolver):
    """Reuse a branch only within its original database context and FK."""

    def __init__(self, edge):
        super().__init__(edge.resolve)
        self._edge = edge
        self._state = None

    def reset(self):
        super().reset()
        self._state = None

    def load(self):
        # Use a keyed cache here so even a cache hit passes authorization.
        edge = self._edge.for_read()
        edge.check()
        key = edge.key()
        state = (key, edge.options.store, edge.table.db.environment_snapshot())
        if self._state != state:
            self.cached_value = edge.resolve(key)
            self._state = state
        return self.cached_value


@dataclass(frozen=True)
class SqlRecord:
    table: SqlTable
    pkey: object
    ignore_missing: bool
    virtual_columns: str | None
    context: str | None
    store: _Store
    authorize: _Authorize | None
    joinConditions: dict

    def setJoinCondition(self, target_fld, from_fld, condition, one_one=False, **kwargs):
        """Add a server-side filter for one directed edge, as in GenroPy SqlRecord."""
        self.joinConditions[join_key(target_fld, from_fld)] = dict(
            condition=condition, one_one=one_one, params=kwargs)

    def output(self, mode, resolver_one=True, resolver_many=True):
        if mode != 'bag':
            raise UnsupportedFeatureError("record supports output('bag') only")
        for setting in (resolver_one, resolver_many):
            if setting is not None and not isinstance(setting, (bool, str)):
                raise TypeError('Expected a boolean or resolver name')
        db = self.table.db
        store = self.store if self.store is not None else db.currentEnv.get('storename')
        options = _Options(resolver_one, resolver_many, self.context, store,
                           self.authorize, self.virtual_columns, deepcopy(self.joinConditions),
                           db.currentConnectionName)
        options.check(self.table, None)
        where, params = self.table._key_selector(self.pkey)
        return options.read(self.table, where, params, self.ignore_missing)


@dataclass(frozen=True)
class _Options:
    one: _Setting
    many: _Setting
    context: str | None
    store: _Store
    authorize: _Authorize | None
    virtual: str | None
    conditions: dict
    channel: str

    def check(self, table, source):
        _check_store(table.db, self.store)
        if table.db.currentConnectionName != self.channel:
            raise UnsupportedFeatureError('Record resolver cannot change connection channel')
        if self.authorize is not None and not self.authorize(table, source):
            raise PermissionError(f'Read denied for {table.fullname}')

    def join_for(self, node):
        join = node.attr
        if not self.conditions:
            return join
        target, source = join['one_relation'], join['many_relation']
        if join['mode'] == 'M':
            target, source = source, target
        extra = self.conditions.get(node.label) or self.conditions.get(join_key(target, source))
        if not extra:
            return join
        return dict(join, extra=extra, one_one=join.get('one_one') or extra.get('one_one'))

    def setting(self, join):
        return self.many if join['mode'] == 'M' and not join.get('one_one') else self.one

    def columns(self, table):
        columns = ['*']
        for field in (self.virtual or '').split(','):
            field = field.strip().lstrip('$')
            if not field or field.startswith('@'):
                continue
            if field not in table.model.virtual_columns:
                raise ValueError(f'Unknown virtual column {table.fullname}.{field}')
            columns.append('$' + field)
        # GenroPy's record compiler selects virtual keys used by forward joins.
        for node in table.db.model.relations.get_item(table.fullname) or ():
            join = self.join_for(node)
            if not self.setting(join):
                continue
            condition = RecordJoin.from_node(table, node)
            fields = list(condition.sources) if condition else []
            if join['mode'] == 'O':
                if join.get('virtual'):
                    fields.append(join['many_relation'].rsplit('.', 1)[1])
                if isinstance(join.get('storefield'), str):
                    fields.append(join['storefield'])
            columns.extend('$' + f for f in fields if f in table.model.virtual_columns)
        return ','.join(dict.fromkeys(columns))

    def read(self, table, where, params, ignore_missing=True):
        params = {name: literal(value) for name, value in params.items()}
        # GenroPy compiledRecordQuery uses the key and explicit predicates only.
        # Collections use a separate query in _Edge.selection with normal filters.
        row = table.query(columns=self.columns(table), where=where, sqlparams=params,
                          ignore_partition=True, exclude_draft=False,
                          exclude_logical_deleted=False).fetchRecord(ignoreMissing=ignore_missing)
        result = RecordBag()
        if row is None:
            return result
        row = dict(row)
        for name, value in row.items():
            result.set_item(name, value)
        _bind_composites(table, result)
        for node in table.db.model.relations.get_item(table.fullname) or ():
            self.attach(table, node, result)
        return result

    def attach(self, table, node, result):
        """Derive both the executor and the wire attributes from one model join."""
        join = self.join_for(node)
        forward = join['mode'] == 'O'
        collection = not forward and not join.get('one_one')
        setting = self.setting(join)
        if not setting:
            return
        prefix = node.label + '.'
        virtual = self.virtual and ','.join(
            part.strip()[len(prefix):] for part in self.virtual.split(',')
            if part.strip().startswith(prefix))
        source, target = join['many_relation'], join['one_relation']
        if not forward:
            source, target = target, source
        target_table, field = target.rsplit('.', 1)
        related = table.db.table(target_table)
        store = _relation_store(join, related, self.store)
        options = replace(self, virtual=virtual, store=store)
        local = source.rsplit('.', 1)[1]
        attrs = dict(mode=join['mode'], _from_fld=source, _target_fld=target,
                     _sqlContextName=self.context, _virtual_columns=virtual)
        if store is not None and (forward or join.get('_storename') is not None):
            attrs['_storename'] = store
        if isinstance(setting, str):
            attrs['_resolver_name'] = setting
        order = None
        if forward:
            attrs.update(_auto_relation_value=local, _storefield=join.get('storefield'),
                         _resolver_kwargs=deepcopy(join.get('resolver_kwargs')))
            if join.get('eager_one'):
                attrs['_eager_one'] = join['eager_one']
        else:
            attrs.update(_relation_value=result[local], _onDelete=join.get('onDelete'))
            if collection:
                order = join.get('many_order_by') or related.attributes.get('order_by')
                attrs['_many_order_by'] = order
            else:
                attrs['one_one'] = join['one_one']
        condition = RecordJoin.from_node(table, node)
        parent = result if forward else None
        fixed = result[local]
        if condition and not forward:
            # Snapshot local fields without opening a branch to obtain a nested value.
            nested = {path.split('.')[0] for path in condition.sources if path.startswith('@')}
            if nested:
                parent = Bag({n.label: n.static_value for n in result if not n.label.startswith('@')})
                for label in nested:
                    branch = table.db.model.relations.get_node(f'{table.fullname}.{label}')
                    if not branch or branch.attr['mode'] != 'O':
                        raise UnsupportedFeatureError(f'Expected a forward dependency on {label}')
                    replace(self, one=True).attach(table, branch, parent)
            else:
                fixed = condition.values(result)
        edge = _Edge(options=options, table=related, label=node.label, field=field,
                     collection=collection, order=order, parent=parent,
                     local=local, fixed=fixed, join=join, condition=condition)
        result.set_item(node.label, _RelationResolver(edge), _attributes=attrs)


@dataclass(frozen=True)
class _Edge:
    options: _Options
    table: SqlTable
    label: str
    field: str
    collection: bool
    order: str | None
    parent: Bag | None
    local: str
    fixed: object
    join: dict
    condition: RecordJoin | None

    def for_read(self):
        field = self.join.get('storefield')
        if self.join['mode'] != 'O' or field is None or field is False:
            return self
        if not isinstance(field, str) or not field or field.startswith('@') or '.' in field:
            raise ValueError(f'Invalid storefield for {self.label}')
        node = self.parent.get_node([field])
        if node is None or node.resolver is not None:
            raise ValueError(f'Missing scalar storefield {field!r} for {self.label}')
        store = node.static_value
        if store is None:
            return self
        return replace(self, options=replace(self.options, store=store))

    def check(self):
        self.options.check(self.table, self.label)
        if self.condition:
            check_paths(self.table, self.condition.traversals, self.options.check)
        if self.join.get('extra'):
            check_paths(self.table, filter_paths(self.join['extra']), self.options.check)

    def key(self):
        if self.parent is None:
            return self.fixed
        if self.condition:
            return self.condition.values(self.parent)
        return self.parent[self.local]

    def resolve(self, key):
        if self.join.get('external_relation'):
            raise UnsupportedFeatureError(f'External relation {self.label}')
        if self.condition:
            where, params = self.condition.bind(key)
            return self.read(where, params)
        if key is None:
            return Bag()
        model = self.table.model
        fields = model.physical_columns(self.field)
        values = self.table.db.write_compiler.key_values(model, key, field=self.field)
        if any(value is None for value in values):
            return Bag()
        conditions, params = [], {}
        for index, (field, value) in enumerate(zip(fields, values)):
            name = f'__relation_key_{index}'
            params[name] = literal(value)
            if self.join.get('case_insensitive') and isinstance(value, str):
                conditions.append(f'LOWER(${field}) = LOWER(:{name})')
            else:
                conditions.append(f'${field} = :{name}')
        return self.read(' AND '.join(conditions), params)

    def read(self, where, params):
        field = self.join.get('storefield')
        if self.join['mode'] == 'M' and field is not None and field is not False:
            # The discriminator lives on the child. Keep the predicate on both
            # the selection and its individual row reads (including one_one).
            model = self.table.model
            if not isinstance(field, str) or field not in model.columns and field not in model.virtual_columns:
                raise ValueError(f'Invalid storefield {field!r} for {self.label}')
            _check_store(self.table.db, False)
            where = f'({where}) AND (${field} IS NULL OR ${field} = :__record_store)'
            params['__record_store'] = '_main_db'
        if self.join.get('extra'):
            predicate, bindings = extra_filter(self.join['extra'])
            where = f'({where}) AND ({predicate})'
            params.update(bindings)
        if not self.collection:
            return self.options.read(self.table, where, params)
        return self.selection(where, params)

    def selection(self, where, params):
        pkey = self.table.pkey
        if not pkey:
            raise UnsupportedFeatureError('Selection rows require a primary key')
        keys = self.table.model.physical_columns(pkey)
        order = ','.join(filter(None, (self.order, *('$' + k for k in keys))))
        rows = self.table.query(columns=self.options.columns(self.table), where=where,
                                sqlparams=params, order_by=order).fetch()
        result = RecordBag()
        for row in rows:
            key = _composite_value(row, keys) if len(keys) > 1 else row[pkey]
            attrs = dict(row)
            attrs[pkey] = key
            attrs.update(_pkey=str(key), _relation_value=key, _from_fld='',
                         _target_fld=f'{self.table.fullname}.{pkey}',
                         _sqlContextName=self.options.context)
            if self.options.store is not None:
                attrs['_storename'] = self.options.store
            if self.options.one:
                if isinstance(self.options.one, str):
                    attrs['_resolver_name'] = self.options.one

                def load(key=key):
                    self.check()
                    selector, bindings = self.table._key_selector(key)
                    return self.options.read(self.table, f'({where}) AND ({selector})',
                                             {**params, **bindings})
                value = _Resolver(load)
            else:
                value = Bag(dict(row))
                _bind_composites(self.table, value)
            result.set_item([str(key)], value, _attributes=attrs, _remove_null_attributes=False)
        return result
