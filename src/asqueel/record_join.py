"""Translate a model ON predicate to a filtered read of the opposite table."""

from __future__ import annotations

from dataclasses import dataclass
import re

from .compiler import model_join_condition
from ._sql_parameters import substitute_parameters
from .contracts import UnsupportedFeatureError


_REFERENCE = re.compile(r"(?<!\w)(?:\$\w+|@\w+(?:\.@?\w+)+)")


def _forward_label(table, node):
    """A reverse node has a different name, but ON always uses forward spelling."""
    join = node.attr
    if join['mode'] == 'O':
        return node.label
    owner = join['many_relation'].rsplit('.', 1)[0]
    for edge in table.db.model.relations.get_item(owner):
        if edge.attr['mode'] == 'O' and edge.attr['many_relation'] == join['many_relation']:
            return edge.label
    raise ValueError(f'No forward relation for {join["many_relation"]}')


def literal(value):
    """Keep record data out of the compiler's symbolic WHERE expansion."""
    if isinstance(value, bytes):
        value = value.decode()
    if isinstance(value, str) and value.startswith(('$', '@')):
        return '\\' + value
    return value


def join_key(target, source):
    return f'{target}_{source}'.replace('.', '_')


def filter_paths(extra):
    return tuple(m[0] for m in _REFERENCE.finditer(extra['condition']) if m[0].startswith('@'))


def _placeholder(name, value, sql, match, params):
    # PostgreSQL needs a type even when the first use is just an IS NULL
    # test. SQL NULL also handles open bounds without an untyped parameter.
    if value is None:
        return 'NULL'
    params[name] = literal(value)
    if isinstance(params[name], str) and re.match(r'\s+IS\s+(?:NOT\s+)?NULL\b', sql[match.end():], re.I):
        return f'CAST(:{name} AS TEXT)'
    return ':' + name


def extra_filter(extra):
    """Adapt a trusted setJoinCondition filter to the target query's namespace."""
    condition = re.sub(r'\$tbl\.(\w+)', r'$\1', extra['condition'])
    values = extra.get('params') or {}
    params = {}

    def bind(match):
        name = match['parameter']
        if name.startswith('env_'):
            return match[0]
        if name not in values:
            raise ValueError(f'Missing join parameter {name!r}')
        return _placeholder('__join_extra_' + name, values[name], condition, match, params)

    return substitute_parameters(condition, bind), params


@dataclass(frozen=True)
class RecordJoin:
    where: str
    sources: tuple[str, ...]
    traversals: tuple[str, ...]

    @classmethod
    def from_node(cls, table, node):
        join = node.attr
        condition = model_join_condition(join)
        if not condition:
            return None
        prefix = _forward_label(table, node) + '.'
        forward = join['mode'] == 'O'
        sources = {}
        traversals = set()

        def rewrite(match):
            ref = match[0]
            one_side = ref.startswith(prefix)
            path = ref.removeprefix(prefix).removeprefix('$')
            if one_side == forward:
                if path.startswith('@'):
                    traversals.add(path)
                    return path
                return '$' + path
            if table.column(path) is None:
                raise ValueError(f'Unknown source field {table.fullname}.{path}')
            return sources.setdefault(path, f':__join_value_{len(sources)}')

        where = _REFERENCE.sub(rewrite, condition)
        return cls(f'({where})', tuple(sources), tuple(sorted(traversals)))

    def values(self, parent):
        return tuple(parent[path] for path in self.sources)

    def bind(self, values):
        inputs = {f'__join_value_{i}': value for i, value in enumerate(values)}
        params = {}

        def bind(match):
            name = match['parameter']
            if name not in inputs:
                return match[0]
            return _placeholder(name, inputs[name], self.where, match, params)

        return substitute_parameters(self.where, bind), params


def check_paths(table, paths, check):
    """Validate any further target-side joins against the server model."""
    for path in paths:
        current = table
        for label in path.split('.')[:-1]:
            edge = current.db.model.relations.get_node(f'{current.fullname}.{label}')
            if edge is None:
                raise ValueError(f'Unknown relation {current.fullname}.{label}')
            join = edge.attr
            if join['mode'] == 'M' and not join.get('one_one'):
                raise UnsupportedFeatureError(f'Expected a single record on {path}')
            target = join['one_relation' if join['mode'] == 'O' else 'many_relation']
            current = current.db.table(target.rsplit('.', 1)[0])
            check(current, label)
