"""Notify native readers of edits to declared column attributes.

Keep the recipe immutable. Each compiler consumes the same revision independently.
Copies returned to callbacks are regular containers and never notify the model.
"""


from genro_bag import Bag, BagNode


class _Dict(dict):
    def __init__(self, value, notify):
        self._changed = notify
        super().__init__((k, _watch(v, notify)) for k, v in value.items())

    def __reduce__(self):
        return dict, (dict(self),)

    def __setitem__(self, key, value):
        super().__setitem__(key, _watch(value, self._changed))
        self._changed()

    def __delitem__(self, key):
        super().__delitem__(key)
        self._changed()

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def _merge(self, values):
        self.update(values)
        return self

    __ior__ = _merge

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key, *default):
        present = key in self
        value = super().pop(key, *default)
        if present:
            self._changed()
        return value

    def popitem(self):
        item = super().popitem()
        self._changed()
        return item

    def clear(self):
        if self:
            super().clear()
            self._changed()


def _mutator(method):
    def mutate(self, *args, **kwargs):
        result = method(self, *args, **kwargs)
        self._changed()
        return result
    return mutate


class _List(list):
    def __init__(self, value, notify):
        self._changed = notify
        super().__init__(_watch(v, notify) for v in value)

    def __reduce__(self):
        return list, (list(self),)

    def __setitem__(self, key, value):
        if isinstance(key, slice):
            value = [_watch(v, self._changed) for v in value]
        else:
            value = _watch(value, self._changed)
        super().__setitem__(key, value)
        self._changed()

    def append(self, value):
        self.insert(len(self), value)

    def extend(self, values):
        self[len(self):] = values

    def insert(self, index, value):
        super().insert(index, _watch(value, self._changed))
        self._changed()

    def _extend(self, values):
        self.extend(values)
        return self

    __iadd__ = _extend
    __imul__ = _mutator(list.__imul__)
    __delitem__ = _mutator(list.__delitem__)
    clear = _mutator(list.clear)
    pop = _mutator(list.pop)
    remove = _mutator(list.remove)
    reverse = _mutator(list.reverse)
    sort = _mutator(list.sort)


def _watch(value, notify):
    if type(value) is dict or isinstance(value, _Dict):
        return _Dict(value, notify)
    if type(value) is list or isinstance(value, _List):
        return _List(value, notify)
    return value


def observe(model, table, column):
    # Dynamic method columns are already supplied from the current environment.
    if column.structnode is None:
        return
    original = column.attributes
    key = (table.pkg.name, table.name, column.name)

    def changed():
        model._read_edits[key] = (original, column)
        model._read_revision += 1

    column.attributes = _Dict(original, changed)


class _RelationNode(BagNode):
    __slots__ = ()

    def set_attr(self, *args, **kwargs):
        # Even a no-op or trigger=False can replace the backing dict.
        # Bag sends no notification in those cases.
        watched = getattr(self, '_attr', None)
        try:
            return super().set_attr(*args, **kwargs)
        finally:
            if isinstance(watched, _Dict) and self.attr is not watched:
                watched._changed()


class RelationRegistry(Bag):
    _node_class = _RelationNode


def observe_relation(model, table, node):
    """Invalidate readers only when the effective predicate of this traversal changes."""
    key = (table, node.label.removeprefix('@'))

    def predicate():
        attrs = node.attr
        for name in ('join_on', 'cnd', 'between'):
            if attrs.get(name):
                return name, attrs[name]
        return None

    original = predicate()

    def changed():
        # BagNode.attr is read-only as a property. Direct item writes bypass
        # Bag events, while set_attr can replace its backing mapping.
        if not isinstance(node.attr, _Dict):
            node._attr = _Dict(node.attr, changed)
        current = predicate()
        edits = model._read_conditions
        if current == edits.get(key, original):
            return
        if current == original:
            edits.pop(key, None)
        else:
            edits[key] = current
        model._read_revision += 1

    changed()
