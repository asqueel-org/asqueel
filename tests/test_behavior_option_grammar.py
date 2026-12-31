"""Declaration-only contracts: no live-model or provider construction."""
from pathlib import Path
import importlib.util
import json

import pytest
from asqueel import SqlDatabaseConfig, SqlBuilder
from asqueel.configuration import _copy_recipe, compose_recipe


def source():
    b = SqlDatabaseConfig()
    db = b.source.db('grammar')
    table = db.packages().package('app').table('item')
    return b, db, table


def complete_example(**kwargs):
    path = Path(__file__).parents[1] / 'examples/model_grammar/configure.py'
    spec = importlib.util.spec_from_file_location('grammar_example', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.source(**kwargs)


def test_invoice_example_is_buildable_without_expansion_or_provider_resolution(monkeypatch):
    from asqueel import model_expansion, object_tree_renderer
    def forbidden(*args, **kwargs):
        pytest.fail('Source grammar must not resolve objects or expand options')
    monkeypatch.setattr(object_tree_renderer.SqlObjectRenderer, 'preprocess', forbidden)
    monkeypatch.setattr(model_expansion, 'expand_options', forbidden)
    b = complete_example()
    nodes = [node for _, node in b.source.query('#p,#n', deep=True)]
    assert not any(node.node_tag == 'column' and node.get_attr('name') in (
        'id', '__ins_ts', 'hierarchical_pkey') for node in nodes)
    assert b.validate_source() == []
    clone = _copy_recipe(b)
    assert clone.source.get_node('db').get_attr('name') == 'test_invoice_pg'
    compose_recipe(b)  # Configuration composition is also declaration-only.


@pytest.mark.parametrize(('tag', 'kwargs'), [
    ('hierarchical', {'columns': ['code']}), ('counter', {}),
    ('relidx', {'relation': 'owner_id'}),
    ('numbering', {'field': 'code'}),
])
def test_option_signatures_are_closed_and_scoped(tag, kwargs):
    b, db, table = source()
    node = getattr(table.options(), tag)(**kwargs)
    assert node.node_tag == tag
    with pytest.raises(ValueError, match='does not accept'):
        getattr(table.options(), tag)(**kwargs, typoo=True)
    with pytest.raises(ValueError, match='not available'):
        getattr(db.options(), tag)(**kwargs)
    b.validate_source()


def test_merge_disable_reenable_keep_explicit_source_values():
    b, _, table = source()
    opts = table.options()
    opts.relidx('owner_id')
    opts.numbering('code', parameters={'prefix': 'A'})
    opts.numbering('code', parameters={'yearly': True})
    assert table.value.get_node('options.numbering_code').get_attr('parameters') == {'prefix': 'A', 'yearly': True}
    with b.contribution('disable'):
        opts.relidx(False)
    b.validate_source()
    with b.contribution('reenable'):
        opts.relidx(enabled=True)
    assert table.value.get_node('options.relidx').get_attr('relation') == 'owner_id'
    assert _copy_recipe(b).validate_source() == []


def test_named_options_are_independent():
    b, _, table = source()
    opts = table.options()
    assert opts.numbering('first') is not opts.numbering('second')
    b.validate_source()


@pytest.mark.parametrize(('tag', 'kwargs'), [
    ('hierarchical', {'columns': [{'name': 'code', 'size': 10}]}),
    ('hierarchical', {'columns': [{'name': 'code', 'unique': 'yes'}]}),
    ('hierarchical', {'depth': True}), ('hierarchical', {'depth': 0}),
    ('numbering', {'field': 'code', 'parameters': {'bad': float('nan')}}),
])
def test_invalid_payloads_are_rejected_without_instantiating_providers(tag, kwargs):
    _, _, table = source()
    with pytest.raises(ValueError):
        getattr(table.options(), tag)(**kwargs)


def test_grammar_export_and_source_json_preserve_declarations(tmp_path):
    b, _, table = source()
    table.options().hierarchical(columns=[{'name': 'code', 'unique': True}])
    path = tmp_path / 'grammar.json'
    SqlBuilder.to_grammar(path)
    text = path.read_text()
    assert all('"' + tag + '"' in text for tag in b.table_options)
    node, = json.loads(b.source.to_json())
    for label in ('packages', 'app', 'tables', 'item', 'options', 'hierarchical'):
        node, = (child for child in node['value'] if child['label'] == label)
    assert node['attr']['columns'] == [{'name': 'code', 'unique': True}]


def test_removed_declarations_are_not_in_the_grammar(tmp_path):
    b, db, table = source()
    for owner, name in ((db.options(), 'context'), (table.column('id'), 'generation'),
                        (table.options(), 'behavior'), (table.options(), 'pkey_from'),
                        (db.options(), 'macro'), (table.parent_node.parent_node.options(), 'macro'),
                        (table.column('id'), 'normalize')):
        with pytest.raises((AttributeError, ValueError)):
            getattr(owner, name)('invented')
    path = tmp_path / 'grammar.json'
    SqlBuilder.to_grammar(path)
    import json
    grammar = json.loads(path.read_text())
    assert '"context"' not in json.dumps(grammar)
    assert '"generation"' not in json.dumps(grammar)
    assert '"behavior"' not in json.dumps(grammar)
    assert '"provider"' not in json.dumps(grammar)
    assert '"pkey_from"' not in json.dumps(grammar)
    assert '"macro"' not in json.dumps(grammar)
    assert '"normalize"' not in json.dumps(grammar)
    assert '"diagnostics"' not in json.dumps(grammar)


@pytest.mark.parametrize(('tag', 'kwargs'), [
    ('numbering', {'field': 'inv_number'}),
])
def test_legacy_options_reject_provider_bindings(tag, kwargs):
    b, _, table = source()
    getattr(table.options(), tag)(**kwargs)
    b.validate_source()
    with pytest.raises(ValueError, match='does not accept'):
        getattr(table.options(), tag)(**kwargs, provider='app.handler')


def test_existing_resolvers_survive_build_clone_and_composition_without_running(monkeypatch):
    from genro_bag.resolvers import BagCbResolver, EnvResolver
    def forbidden(*args, **kwargs):
        pytest.fail('Resolvers must stay deferred while building the source')
    monkeypatch.setattr(EnvResolver, 'load', forbidden)
    b = complete_example()
    # Exercise a calculated configuration value, not a per-write default.
    b.source.get_node('db.packages.invc.tables.invoice').column(
        'date', default=BagCbResolver(forbidden))
    for builder in (b, _copy_recipe(b), compose_recipe(b)):
        assert builder.validate_source() == []
        invoice = builder.source.get_node('db.packages.invc.tables.invoice')
        assert isinstance(invoice.value.get_node('columns.date').get_attr('default'), BagCbResolver)
        assert isinstance(builder.source.get_node('db.connection').get_attr('password'), EnvResolver)
    # Ordinary Python callbacks must be wrapped in the existing resolver.
    with pytest.raises(ValueError, match='BagResolver'):
        b.source.get_node('db.packages.invc.tables.customer').options().numbering(
            'invalid', parameters={'value': forbidden})


def test_review_example_uses_only_real_inventory_tables():
    import json
    b = complete_example()
    root = Path(__file__).parents[1]
    inventory = json.loads((root / 'docs/design/evidence/test-invoice-model-inventory.json').read_text())
    # The checked-in coverage table is derived from the inventory, including inherited tables.
    coverage = (root / 'docs/design/43-test-invoice-model-coverage.md').read_text()
    assert set(inventory['model_files_per_package']) == {'sys', 'adm', 'invc'}
    for _, node in b.source.query('#p,#n', deep=True):
        if node.node_tag == 'table':
            package = node.parent_node.parent_node.get_attr('name')
            assert f'| {package}.{node.get_attr("name")} |' in coverage


def test_alias_table_is_deferred_but_virtual_relation_remains():
    b, _, table = source()
    with pytest.raises((AttributeError, ValueError)):
        table.aliasTable('customer', relation_path='@invoice_id.@customer_id')
    table.virtualRelation('customer', relation='@invoice_id.@customer_id')
    for builder in (b, _copy_recipe(b), compose_recipe(b)):
        assert builder.validate_source() == []
        node = builder.source.get_node('db.packages.app.tables.item.virtualRelation_customer')
        assert node.get_attr('relation') == '@invoice_id.@customer_id'


def test_tenant_is_not_an_option_of_the_grammar():
    _, _, table = source()
    with pytest.raises(AttributeError, match="'tenant'"):
        table.options().tenant()


def test_recursive_relation_survives_composition_and_tytx(tmp_path):
    b, db, table = source()
    table.column('id', dtype='I')
    table.column('parent_id', dtype='I').relation('app.item.id', relation_name='children')
    table.recursiveRelation('ancestors', relation='@parent_id')
    table.recursiveRelation('descendants', relation='@children')
    path = tmp_path / 'tree.tytx'
    path.write_text(b.source.to_tytx())
    for recipe in (b, path):
        item = compose_recipe(recipe).source['db.packages.app.tables.item']
        assert item.value['recursiveRelation_ancestors'].get_attr('relation') == '@parent_id'
        assert item.value['recursiveRelation_descendants'].get_attr('relation') == '@children'


@pytest.mark.parametrize('bad', [dict(relation='parent'), dict(relation='@children', through='parent')])
def test_recursive_relation_rejects_non_paths(bad):
    _, _, table = source()
    with pytest.raises(ValueError, match='relation path'):
        table.recursiveRelation('tree', **bad)
