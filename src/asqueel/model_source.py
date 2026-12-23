"""Compose defaults and resolve source types and references before model resolution."""
from __future__ import annotations

from copy import deepcopy
import inspect

from .configuration import _copy_recipe
from .model_sections import Option


def attributes(node):
    return deepcopy({key: value for key, value in node.attr.items() if key != '_meta'})


def options(node):
    container = node.value.get_node('options') if node.value is not None else None
    if container is None:
        return {}
    return {child.label: Option(child.node_tag, attributes(child)) for child in container.value or ()}


def prepare_source(builder, *, implementation=None):
    """Owned copy of a composed recipe with signature defaults, types, options and references resolved.

    ``implementation``, when given, is written on the ``db`` node before options expand.
    """
    builder = _copy_recipe(builder)
    for _, node in builder.source.query('#p,#n', deep=True, iter=True):
        current = node
        while current is not None and current.node_tag != 'connection':
            current = current.parent_node
        if current is not None:
            continue
        owner = (node.parent_bag._builder if node._get_meta('subbuilder')
                 else node._resolve_builder())
        info = owner._get_schema_info(node.node_tag)
        signature_defaults = []
        for name, (_, _, default) in (info.get('call_args_validations') or {}).items():
            if name in node.attr or default is inspect.Parameter.empty or default is None:
                continue
            # indexed is a physical-FK default. Materializing it on a logical
            # relation would turn an omitted option into a forbidden declaration.
            if (node.node_tag == 'relation' and name == 'indexed'
                    and not node.attr.get('foreign_key')):
                continue
            node.attr[name] = deepcopy(default)
            signature_defaults.append(name)
        if signature_defaults:
            # Builders may share grammar metadata between nodes of the same tag.
            # Default provenance belongs to this declaration, not to its siblings.
            node.attr['_meta'] = {**(node.attr.get('_meta') or {}),
                                  'signature_defaults': signature_defaults}
        # Administrative root attributes belong to connection_settings, not the model.
        if node.node_tag == 'db':
            for name in ('conninfo', 'connect_kwargs'):
                node.attr.pop(name, None)
        _, values = owner.runtime_values(node)
        meta = node.attr.get('_meta')
        node.attr.clear()
        node.attr.update(deepcopy(values))
        if meta is not None:
            node.attr['_meta'] = meta
    if implementation is not None:
        builder.source.get_node('db').attr['implementation'] = implementation
    resolve_source_types(builder)
    from .model_expansion import expand_options
    expand_options(builder)
    resolve_source_references(builder)
    return builder


def resolve_source_types(builder):
    """Package types are available before options inspect existing columns."""
    from .catalog import SqlModelCatalog
    from .elements import DTYPE
    from typing import get_args
    catalog = SqlModelCatalog(builder)
    from .key_types import FORBIDDEN, is_citext, key_fields
    known = set(get_args(DTYPE))
    for (namespace, table_name), entry in catalog.tables.items():
        pkg = catalog.packages.get(namespace)
        aliases = options(pkg) if pkg is not None else {}
        for name, column in entry['family'].items():
            dtype = column.get_attr('dtype')
            if dtype is not None and dtype not in known:
                if is_citext(dtype) and name in key_fields(catalog).get((namespace, table_name), ()):
                    raise ValueError(f'{namespace}.{table_name}.{name}: {FORBIDDEN}')
                alias = aliases.get('type_' + dtype)
                if alias is None:
                    raise ValueError(f'{namespace}.{table_name}.{name}: unknown dtype {dtype!r}')
                defaults = {key: value for key, value in alias.attributes.items() if key != 'name'}
                column.attr.update({key: value for key, value in defaults.items() if key not in column.attr})
                column.attr['dtype'] = defaults['dtype']


def resolve_source_references(builder):
    """Resolve references after all option-generated structures are present."""
    from .catalog import SqlModelCatalog
    from .common import SQL_ACTIONS, split_names
    resolve_source_types(builder)
    catalog = SqlModelCatalog(builder)
    for (namespace, table_name), entry in catalog.tables.items():
        pkey = entry['node'].get_attr('pkey')
        if (namespace in catalog.packages and isinstance(pkey, str) and ',' in pkey
                and pkey not in entry['composites']):
            raise ValueError(f"{namespace}.{table_name}: pkey {pkey!r} is not a column or a compositeColumn")
        for path, owner, relation in entry['relations']:
            attrs = relation.attr
            target = attrs['related_column'].split('.')
            if len(target) == 2 and target[0] not in catalog.packages and (namespace, target[0]) in catalog.tables:
                attrs['related_column'] = namespace + '.' + attrs['related_column']
            column = relation.parent_node
            group = column.get_attr('group')
            if attrs.get('one_group') is None and group and group != '_':
                # DbModelSrc.relation moves the FK display group to the
                # one-side relation unless one_group was supplied.
                attrs['one_group'] = group
                column.attr.update({'group': '_', 'one_group': group})
            # onDuplicate is opaque legacy data (including False and recursive).
            defaults = (attrs.get('_meta') or {}).get('signature_defaults', ())
            if ('deferred' not in attrs or 'deferred' in defaults) and (
                    str(attrs.get('onDelete') or '').lower().startswith('setnull')
                    or SQL_ACTIONS.get(str(attrs.get('onDelete_sql')).lower()) == 'SET NULL'):
                attrs['deferred'] = True
    # Repeat for chains of inferred foreign-key columns (forward references).
    for _ in range(len(catalog.relations) + 1):
        changed = False
        for path, relation in catalog.relations:
            owner = relation.parent_node
            if owner.node_tag != 'column':
                continue
            parts = relation.get_attr('related_column').split('.')
            target = catalog.tables.get(tuple(parts[:2]))
            if target is None:
                continue  # The domain validator reports the full path.
            names = parts[2:] or split_names(target['node'].get_attr('pkey'))
            if len(names) != 1 or names[0] not in target['columns']:
                continue
            remote = target['columns'][names[0]]
            dtype = remote.get_attr('dtype') or ('A' if remote.get_attr('size') else None)
            dtype = {'serial': 'L', 'serial4': 'I'}.get(dtype, dtype)
            if owner.get_attr('dtype') is None and dtype is not None:
                owner.attr['dtype'] = dtype
                if remote.get_attr('size') is not None and owner.get_attr('size') is None:
                    owner.attr['size'] = remote.get_attr('size')
                changed = True
        if not changed:
            break
    # Weak relations have no FK but the legacy model indexes their physical
    # ends. Do this after inference, including composite owners, once only.
    for _, relation in catalog.relations:
        if relation.get_attr('foreign_key') or not relation.get_attr('indexed', True):
            continue
        owner = relation.parent_node
        if owner.node_tag not in ('column', 'compositeColumn'):
            continue  # A virtual scalar must not become a physical index.
        parts = relation.get_attr('related_column').split('.')
        target = catalog.tables.get(tuple(parts[:2]))
        if target is None:
            continue
        pkey = target['node'].get_attr('pkey')
        names = parts[2:] or split_names(target['composites'][pkey].get_attr('columns')
                                         if pkey in target['composites'] else pkey)
        remote = target['family'].get(names[0]) if len(names) == 1 else None
        for column in (owner, remote):
            if column is None:
                continue
            if column.node_tag == 'compositeColumn':
                if not column.get_attr('unique'):
                    table = column.parent_node.parent_node
                    members = split_names(column.get_attr('columns'))
                    existing = [idx for idx in table.value.get_item('indexes') or ()
                                if split_names(idx.get_attr('columns')) == members]
                    if existing:
                        if any(idx.get_attr('where') or idx.get_attr('method') not in (None, 'btree')
                               for idx in existing):
                            raise ValueError(f'{table.label}: partial/non-btree index cannot cover weak relation {members}')
                    else:
                        table.index(columns=column.get_attr('columns'))
            elif column.node_tag == 'column':
                defaults = (column.attr.get('_meta') or {}).get('signature_defaults', ())
                if 'indexed' not in column.attr or 'indexed' in defaults:
                    column.attr['indexed'] = True


def require_write_capabilities(table):
    """Refuse the write cycle, before hooks and I/O, while a declaration is not executed.

    ``table`` is a DbTableObj. Each implementation step removes what it executes.
    """
    from .contracts import UnsupportedFeatureError
    executed = {'sysFields', 'hierarchical', 'counter', 'relidx', 'attachments'}
    enabled = [name for name, option in table.options.items() if option.attributes.get('enabled', True)]
    if any(table.options[name].tag == 'numbering' for name in enabled) and table.db.adapter.dialect != 'postgres':
        raise UnsupportedFeatureError('numbering requires PostgreSQL')
    pending = [f'option {name}' for name in enabled
               if name not in executed and table.options[name].tag not in ('fullText', 'embedding', 'numbering')]
    for name, column in table.columns.items():
        pending.extend(f'{name}.{child.tag}' for child in column.values() if child.tag != 'relation')
        if column.attributes.get('default_from') is not None:
            pending.append(f'{name}.default_from')
    if pending:
        raise UnsupportedFeatureError(
            f'{table.fullname}: write execution of {", ".join(pending)} is not available in this release')
