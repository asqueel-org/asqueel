"""Syntax validation only: no model expansion, provider lookup or I/O."""
from __future__ import annotations

import math
from genro_bag import BagResolver

from .option_elements import NAMED_OPTIONS

REQUIRED = {
    'relidx': ('relation',),
}


def option_label(tag, attributes):
    key = NAMED_OPTIONS.get(tag)
    return f'{tag}_{attributes[key]}' if key else tag


def source_payload(value, path):
    if isinstance(value, BagResolver):
        return  # Preserve existing resolvers without calling or serializing them.
    if value is None or type(value) in (str, bool, int):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            source_payload(item, path)
        return
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for key, item in value.items():
            source_payload(item, f'{path}.{key}')
        return
    raise ValueError(f'{path}: expected source data or BagResolver, not bare callbacks or live objects')


def nonempty(value, path):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{path}: expected a nonempty string')


def names(value, path, *, hierarchical=False):
    if value is None:
        return
    items = value.split(',') if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ValueError(f'{path}: expected field names')
    seen = set()
    for item in items:
        if hierarchical and isinstance(item, dict):
            if set(item) - {'name', 'unique'} or 'name' not in item:
                raise ValueError(f'{path}: hierarchical columns accept only name and unique')
            if 'unique' in item and not isinstance(item['unique'], bool):
                raise ValueError(f'{path}: unique requires bool')
            item = item['name']
        nonempty(item, path)
        if item.strip() in seen:
            raise ValueError(f'{path}: duplicate field {item!r}')
        seen.add(item.strip())


def validate_option(tag, parent, attributes):
    existing = parent.value.get_node(option_label(tag, attributes)) if parent.value is not None else None
    spec = {**(existing.attr if existing is not None else {}), **attributes}
    if spec.get('enabled', True):
        required = REQUIRED.get(tag, ())
        for key in required:
            if spec.get(key) is None or spec[key] == '' or spec[key] == [] or spec[key] == ():
                raise ValueError(f'{tag}.{key}: required when enabled')
    for key in ('linked_to', 'field', 'parent', 'relation', 'caption_field'):
        if spec.get(key) is not None:
            nonempty(spec[key], f'{tag}.{key}')
    for key in ('columns', 'scope'):
        names(spec.get(key), f'{tag}.{key}', hierarchical=tag == 'hierarchical' and key == 'columns')
    for key, value in spec.items():
        if key != '_meta':
            source_payload(value, f'{tag}.{key}')
