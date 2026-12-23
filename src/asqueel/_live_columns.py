"""Notify native readers of edits to declared column attributes.

Keep the recipe immutable. Each compiler consumes the same revision independently.
Copies returned to callbacks are regular containers and never notify the model.
"""
from copy import deepcopy


class _Dict(dict):
    def __init__(self, value, notify):
        self._changed = notify
        super().__init__((k, _watch(v, notify)) for k, v in value.items())

    def __deepcopy__(self, memo):
        return deepcopy(dict(self), memo)

    def __setitem__(self, key, value):
        super().__setitem__(key, _watch(value, self._changed))
        self._changed()

    def __delitem__(self, key):
        super().__delitem__(key)
        self._changed()

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def __ior__(self, values):
        self.update(values)
        return self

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


class _List(list):
    def __init__(self, value, notify):
        self._changed = notify
        super().__init__(_watch(v, notify) for v in value)

    def __deepcopy__(self, memo):
        return deepcopy(list(self), memo)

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

    def __iadd__(self, values):
        self.extend(values)
        return self

    def __imul__(self, n):
        super().__imul__(n)
        self._changed()
        return self

    def _mutator(method):
        def mutate(self, *args, **kwargs):
            result = method(self, *args, **kwargs)
            self._changed()
            return result
        return mutate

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
