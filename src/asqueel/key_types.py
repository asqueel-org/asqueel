"""Columns whose equality identifies a row or connects two rows."""
from collections import defaultdict
from collections.abc import Mapping
import re

from .common import split_names

FORBIDDEN = 'citext is forbidden in primary keys and relation keys, including virtual relations'
# Direct equality in declarative correlated queries. Ignore SQL literals and comments.
_SKIP = re.compile(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/", re.S)
_FIELD = r'(?:\$\w+|(?:@\w+\.)+\w+)'
_OPERAND = rf'(?:{_FIELD}|#THIS\.\w+|:var_\w+)'
_PAIR = re.compile(rf'({_OPERAND})\s*=\s*({_OPERAND})\b', re.I)


def is_citext(value):
    return str(value).split('.')[-1].strip(' "').lower() == 'citext'


def key_fields(catalog, *, foreign_keys=False, primary=True):
    """Expand composite keys and preserve physical names for non-DDL relations."""
    fields = defaultdict(set)

    paths = {}
    edges = []
    for key, table in catalog.tables.items():
        for _, name, edge in table['relations']:
            parts = (edge.get_attr('related_column') or '').split('.')
            if len(parts) == 2 and parts[0] not in catalog.packages:
                parts.insert(0, key[0])
            remote = tuple(parts[:2])
            if name is None or remote not in catalog.tables:
                continue
            paths[key, name] = remote
            if edge.get_attr('name'):
                paths[key, edge.get_attr('name')] = remote
            inverse = edge.get_attr('relation_name') or '_'.join((*key, name))
            paths[remote, inverse] = key
            target = parts[2] if len(parts) == 3 else catalog.tables[remote]['node'].get_attr('pkey')
            edges.append((key, name, edge, remote, target))

    def add(key, name, seen=frozenset()):
        if not name or (key, name) in seen:
            return
        seen = seen | {(key, name)}
        parts = name.split('.')
        for part in parts[:-1]:
            key = paths.get((key, part.lstrip('@')))
        table = catalog.tables.get(key)
        if not table:
            return
        name = parts[-1].lstrip('$')
        if name in table['composites']:
            fields[key].update(split_names(table['composites'][name].get_attr('columns')))
        else:
            fields[key].add(name)
            node = table['virtual_columns'].get(name)
            if node is not None and node.node_tag == 'aliasColumn':
                add(key, node.get_attr('relation_path'), seen)

    if primary:
        for key, table in catalog.tables.items():
            add(key, table['node'].get_attr('pkey'))
    for key, name, edge, remote, target in edges:
        if not (foreign_keys and edge.get_attr('foreign_key') and name not in catalog.tables[key]['virtual_columns']):
            add(key, name)
            add(remote, target)
        for option in ('join_on', 'cnd'):
            expr = edge.get_attr(option)
            if isinstance(expr, str):
                for left, right in _PAIR.findall(_SKIP.sub(' ', expr)):
                    if '@' in (left[0], right[0]):
                        add(key, left)
                        add(key, right)

    for _, node in catalog.nodes:
        if node.node_tag not in ('virtualRelation', 'formulaColumn', 'subQueryColumn'):
            continue
        owner = catalog.table_key(node)
        attrs = node.attr
        query = attrs.get('query') or attrs.get('select') or attrs
        if not isinstance(query, Mapping) or not isinstance(query.get('table'), str):
            continue
        remote = tuple(query['table'].split('.'))
        if remote not in catalog.tables:
            continue
        for clause in (attrs.get('condition'), query.get('where')):
            if not isinstance(clause, str):
                continue
            for left, right in _PAIR.findall(_SKIP.sub(' ', clause)):
                if right.startswith(('$', '@')):
                    left, right = right, left
                if not left.startswith(('$', '@')) or right.startswith(('$', '@')):
                    continue
                local = ('$' + right[6:] if right.startswith('#') else
                         attrs.get(right[1:], (attrs.get('var_kwargs') or {}).get(right[5:])))
                if isinstance(local, str) and re.fullmatch(_FIELD, local):
                    add(owner, local)
                    add(remote, left)
    return fields
