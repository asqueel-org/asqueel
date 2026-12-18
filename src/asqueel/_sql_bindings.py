"""Text bindings for the hierarchical compiler, independent of SQL aliases.

The allocator and scope inheritance retain the established binding rules;
substitution skips SQL literals, quoted identifiers and comments. No Parameter,
Fragment, model state or application environment is written here.
"""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from ._sql_parameters import parameter_matches, substitute_parameters


_INTERNAL = '__asq_'


def _check_name(name):
    if isinstance(name, str) and name.startswith(_INTERNAL):
        raise ValueError(f'Parameter prefix {_INTERNAL!r} is reserved for the compiler: {name}')


class SqlBindings:
    def __init__(self, values=None, *, parent=None, prefix='', dialect='postgres'):
        self.dialect = parent.dialect if parent else dialect
        values = deepcopy(dict(values or {}))
        self.available = dict(parent.available) if parent else {}
        self.available.update(values)
        self.params = parent.params if parent else dict(values)
        self.state = parent.state if parent else {'counter': 0, 'names': set(), 'generated': set()}
        for name in values:
            _check_name(name)
        self.state['names'].update(values)
        self.consumed = parent.consumed if parent else set()
        self.inputs = parent.inputs - values.keys() if parent else set(values)
        self.constants = parent.constants if parent else {}
        self.names = dict(parent.names) if parent else {}
        self.embed_values = dict(parent.embed_values) if parent else {}
        for name in values:
            self.embed_values.pop(name, None)
        if prefix != 'f':
            self.embed_values.update(values)
        self.namespace = _INTERNAL + 'p0_'
        if parent:
            self.state['counter'] += 1
            namespace = self.namespace = f'{_INTERNAL}{prefix}{self.state["counter"]}_'
            for name in values:
                bound = namespace + name
                while bound in self.state['names']:
                    bound = '_' + bound
                self.state['names'].add(bound)
                self.names[name] = bound
                if prefix in ('s', 'f'):
                    self.constants[bound] = values[name]
                self.state['generated'].add(bound)
        else:
            self.names.update({name: name for name in values})

    def check_sql(self, *clauses):
        """Check authored placeholders before any internal names are inserted."""
        for clause in clauses:
            if isinstance(clause, str) and ':' + _INTERNAL in clause:
                for match in parameter_matches(clause, self.dialect):
                    _check_name(match['parameter'])

    def child(self, values, prefix):
        return type(self)(values, parent=self, prefix=prefix)

    def identity(self, bound):
        """Stable key for a bound placeholder. Caller inputs can change at fetch."""
        if bound in self.constants:
            value = self.constants[bound]
            if type(value) in (str, int, bool, date, bytes, type(None)):
                return ('constant', type(value), value)
            if type(value) is Decimal and value.is_finite():
                return ('constant', Decimal, value.as_tuple())
        # Includes environment inputs and opaque locals (unique allocated name).
        return ('parameter', bound)

    def add(self, name, value):
        """Existing allocator for policy/period values, outside caller inputs."""
        name = self.namespace + name
        while name in self.state['names']:
            name = '_' + name
        self.state['names'].add(name)
        self.state['generated'].add(name)
        self.available[name] = deepcopy(value)
        self.names[name] = name
        self.params[name] = self.available[name]
        return name

    def substitute(self, sql):
        def replace(match):
            name = match['parameter']
            if name not in self.names:
                return match[0]
            if name in self.inputs:
                self.consumed.add(name)
            bound = self.names[name]
            self.params[bound] = self.available[name]
            return ':' + bound
        return substitute_parameters(sql, replace, self.dialect)
