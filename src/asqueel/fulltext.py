"""PostgreSQL full-text declarations. The database catalog is shared across packages."""
from __future__ import annotations

import re

from .contracts import UnsupportedFeatureError
from .model_source import options

CATALOG = '_asql_.document'


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[a-z_][a-z0-9_]{0,62}', value):
        raise ValueError(f'Invalid full-text identifier: {value!r}')
    return value


def catalog_spec(database):
    option = options(database).get('fullTextCatalog')
    return option.attributes if option else {}


def declare_catalog(database):
    spec = catalog_spec(database)
    if not spec:
        return
    target = spec.get('table', CATALOG)
    if target.count('.') != 1:
        raise ValueError('fullTextCatalog.table requires package.table')
    pkg, name = map(identifier, target.split('.'))
    identifier(spec.get('language', 'simple'))
    packages = database.value.get_node('packages') if database.value else None
    if packages is None:
        packages = database.packages()
    package = packages.value.get_node(pkg) if packages.value else None
    if package is None:
        package = packages.package(pkg, sqlschema=pkg, sqlprefix=False)
    if package.value and package.value.get_node('tables.' + name):
        return
    table = package.table(name, pkey='id')
    table.column('id', dtype='serial')


def _search_fields(owner, field, language):
    vector = field + '_tsv'
    attrs = {}
    if language:
        # Use the immutable two-argument overload. PostgreSQL maintains it on raw writes too.
        column = owner.node(field)
        name = identifier(column.get_attr('sqlname') or field)
        name = f'"{name}"'
        ref = name if (column.get_attr('dtype') in (None, 'T') and not column.get_attr('size')) else f'({name})::text'
        attrs['sql_generatedExpression'] = f"to_tsvector('{language}'::regconfig, {ref})"
    owner.add(identifier(vector), 'TSV', position='last', required=attrs, indexed={'method': 'gin'})
    owner.formula(field + '_rank', '#TSRANK', position='last', dtype='R')
    text = field if language else 'document_text'
    owner.formula(field + '_snippet', f'#TSHEADLINE(${text})', position='last', dtype='T')


def _link(source, links):
    pk = source.table.get_attr('pkey')
    key = source.node(pk) if pk else None
    if key is None or key.node_tag != 'column':
        raise ValueError(f'{source.key}: document mode needs a single physical primary key')
    name = identifier(source.key.replace('.', '_') + '_' + pk)
    if name in links and links[name] != source.key:
        raise ValueError(f'Conflicting document references: {name}')
    links[name] = source.key
    return name


def _parent(owner, field, expansions):
    col = owner.node(field)
    rel = next((n for n in col.value or () if n.node_tag == 'relation'), None) if col is not None else None
    if rel is None:
        raise ValueError(f'{owner.key}.{field}: maintable_pkey requires a direct relation')
    parts = rel.get_attr('related_column').split('.')
    if len(parts) == 2:
        parts.insert(0, owner.key.split('.')[0])
    parent = expansions.get('.'.join(parts[:2]))
    if parent is None or parent.table.get_attr('pkey') != parts[-1]:
        raise ValueError('maintable_pkey must refer to the parent primary key')
    return parent


def expand_search(database, expansions):
    spec = catalog_spec(database)
    catalog = expansions.get(spec.get('table', CATALOG)) if spec else None
    links, parents, sources = {}, set(), set()
    declarations = [(owner, opt.attributes) for owner in expansions.values()
                    for opt in options(owner.table).values() if opt.name == 'fullText' and opt.enabled]
    if not (spec or declarations):
        return
    if (database.get_attr('implementation') or '').partition(':')[0] not in ('postgres', 'postgres3'):
        raise UnsupportedFeatureError('fullText requires PostgreSQL')
    if catalog:
        catalog.table.attr.update(fts_catalog=spec.get('language', 'simple'), fts_links=links, fts_fields=[])
        for name in ('source_fkey', 'source_column', 'document_language', 'document_text',
                     'name', 'document_type', 'document', 'document_hash', 'preprocess', 'extraction_error'):
            catalog.add(name, 'T', position='last', notnull=name in ('source_fkey', 'source_column', 'document_language'))
        catalog.add('extraction_ts', 'DHZ', position='last')
        _search_fields(catalog, 'document', None)
        catalog.formula('text_preview', 'SUBSTRING($document_text, 1, 200)', position='last', dtype='T')
    for owner, opts in declarations:
        field = identifier(opts['field'])
        col = owner.node(field)
        if (col is None or col.node_tag != 'column' or col.get_attr('encrypted')
                or col.get_attr('dtype') not in (None, 'A', 'T', 'C')):
            raise ValueError(f'{owner.key}.{field}: fullText requires an unencrypted physical text field')
        language = identifier(opts.get('language') or spec.get('language', 'simple'))
        if opts.get('mode', 'local') == 'local':
            if any(opts.get(k) for k in ('maintable_pkey', 'document_type', 'name', 'preprocess')):
                raise ValueError('Document options require mode="document"')
            owner.table.attr.setdefault('fts_local', {})[field] = language
            _search_fields(owner, field, language)
            continue
        if opts['mode'] != 'document' or not catalog or owner is catalog:
            raise ValueError('Expected local or document mode; document requires fullTextCatalog() on the database')
        fk = _link(owner, links)
        sources.add(fk)
        catalog.table.attr['fts_fields'].append((fk, field, language))
        parent_field = opts.get('maintable_pkey')
        parent_fk = None
        if parent_field:
            parent = _parent(owner, parent_field, expansions)
            parent_fk = _link(parent, links)
            if parent_fk == fk:
                raise ValueError('The document parent must be a different table')
            parents.add(parent_fk)
        # Keep resolved identities on the rendered source, never on the user's recipe.
        col.attr.update(fts_source=fk, fts_parent=parent_fk, fts_language=language)
    for name, key in links.items():
        source = expansions[key]
        pk = source.table.get_attr('pkey')
        node = source.node(pk)
        dtype = node.get_attr('dtype') or 'T'
        dtype = {'serial': 'L', 'serial4': 'I'}.get(dtype, dtype)
        attrs = {'size': node.get_attr('size')} if node.get_attr('size') else {}
        col = catalog.add(name, dtype, position='last', required=attrs)
        # A parent can disappear while its attachment survives with a NULL parent.
        # Let the source trigger update the context before checking the FK.
        action = dict(deferred=True) if name in parents else dict(onDelete_sql='cascade')
        catalog.relation(col, key + '.' + pk, relation_name='ltx_documents', onUpdate_sql='cascade', **action)
        if name in sources:
            catalog.table.index(columns=f'{name},source_column,document_language', unique=True,
                                where=f"(source_fkey = '{name}'::text)")
