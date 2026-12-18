"""Native declarations compared with independently captured legacy output.

The XML is used only for expectations, never to construct the native source.
Additional variants cite gnrdbo.sysFields helpers and run without GenroPy.
"""
from pathlib import Path
import runpy

import pytest
from genro_bag import Bag

from asqueel import AsqueelDb, SqlBuilder, SqlDatabaseConfig
from asqueel.model_source import prepare_source
from asqueel.contracts import UnsupportedFeatureError

ORACLE = Path(__file__).parent / 'oracles/test_invoice_pg/source.xml'
BASE_PHYSICAL = {'id', '__ins_ts', '__mod_ts', '__del_ts', '__ins_user'}
BASE_VIRTUAL = {'__record_pointer', '__protecting_reasons', '__is_protected_row',
                '__invalid_reasons', '__is_invalid_row'}


def source():
    builder = SqlDatabaseConfig()
    db = builder.source.db('options', implementation='postgres')
    return builder, db.packages()


def legacy_table(key):
    pkg, name = key.split('.')
    return Bag.from_xml(ORACLE.read_text()).get_node(f'packages.{pkg}.tables.{name}')


def assert_legacy_columns(table, names, key):
    legacy = legacy_table(key)
    for name in names:
        column = table.column(name)
        collection = 'columns' if name in table.columns else 'virtual_columns'
        attrs = dict(legacy.value.get_node(f'{collection}.{name}').attr)
        dtype = attrs.get('dtype') or ('A' if attrs.get('size') else 'T')
        assert column.dtype == dtype, (key, name, 'dtype')
        for field in ('size', 'name_long', 'group', 'unique', 'indexed', 'select', 'sql_formula'):
            # child_count counts $parent_id directly, not through the legacy @_children path.
            if field == 'select' and name == 'child_count':
                continue
            if field in attrs:
                expected = str(attrs[field]) if field == 'size' else attrs[field]
                assert column.attributes.get(field) == expected, (key, name, field)
        for field in ('onInserting', 'onUpdating'):
            assert column.attributes.get(field) == attrs.get(field), (key, name, field)


@pytest.mark.parametrize('key,fields,counter,dynamic', [
    ('invc.product_type', ['description'], True, True),
    ('invc.product_group', ['code', '_row_count'], True, False),
    ('sys.widget', ['name'], False, True),
    ('adm.htag', ['code', 'description'], True, False),
    ('adm.menu', ['label'], True, False),
])
def test_hierarchy_families_match_independent_legacy(key, fields, counter, dynamic):
    builder, packages = source()
    pkg, name = key.split('.')
    table = packages.package(pkg).table(name)
    opts = table.options()
    opts.sysFields(user_upd=False, group_name='!![en]System', syscode=name == 'htag')
    opts.hierarchical(fields)
    if counter:
        opts.counter()
    if dynamic:
        opts.df()
    for field in fields:
        if field != '_row_count':
            table.column(field, name_long='!!' + field.title())
    raw = builder.source.to_json()
    model = AsqueelDb(builder).model
    assert builder.source.to_json() == raw
    assert physical(AsqueelDb(builder).model) == physical(model)
    resolved = model.table(key)
    names = BASE_PHYSICAL | BASE_VIRTUAL | {'parent_id', 'hierarchical_pkey', '_parent_h_pkey', 'child_count', 'hlevel'}
    for field in fields:
        names |= {'hierarchical_' + field, '_parent_h_' + field}
    if counter:
        names |= {'_row_count', '_h_count', '_parent_h_count', '_h_sortcol'}
    if dynamic:
        names |= {'df_fields', 'df_fbcolumns', 'df_custom_templates', 'df_colswidth'}
    if name == 'htag':
        names |= {'__syscode'}
        assert '__protected_by_syscode' not in resolved.columns
    assert_legacy_columns(resolved, names, key)
    assert set(resolved.columns) | set(resolved.virtual_columns) == names | set(fields)
    assert resolved.column('@parent_id.id').table.fullname == key
    assert resolved.column('@_children.id').table.fullname == key
    assert resolved.relations.get_node('@parent_id').attr['joiner']['deferred'] is True
    assert resolved.attributes['group_zzz'] == '!![en]System'
    assert resolved.attributes['logicalDeletionField'] == '__del_ts'
    assert resolved.attributes['lastTS'] == '__mod_ts'
    assert resolved.attributes['order_by'] == ('$_h_sortcol' if counter else '$hierarchical_' + fields[0])
    assert physical(AsqueelDb(builder).model) == physical(model)


def test_counter_full_update_and_dynamic_column_are_structure_only():
    builder, packages = source()
    pkg = packages.package('app')
    table = pkg.table('item', pkey='code')
    table.column('code', dtype='L')
    table.column('parent_id', dtype='L')
    table.column('details', dtype='X').df(source='parent_id')
    opts = table.options()
    opts.sysFields(id=False)
    opts.counter('parent_id')
    opts.fullUpd()
    opts.df(templates='compact')
    model = AsqueelDb(builder).model.table('app.item')
    assert model.columns['__full_mod_ts'].dtype == 'DHZ'
    assert model.columns['__full_mod_ts'].attributes['indexed'] is True
    assert model.columns['_row_count'].dtype == 'L'
    assert model.columns['details']['df'].attributes['source'] == 'parent_id'
    assert model.columns['df_custom_templates'].dtype == 'X'
    assert model.virtual_columns['__record_pointer'].attributes['sql_formula'] == " 'app.item.' || $code "
    assert 'id' not in model.columns


def test_declarative_options_are_preserved_without_new_columns_or_runtime_effects(monkeypatch):
    builder, packages = source()
    table = packages.package('invc').table('customer', pkey='id')
    table.column('id', dtype='L')
    table.column('state')
    opts = table.options()
    opts.retention(field='id', days=60)
    opts.broadcast('state')
    opts.archive()
    opts.enabled_when(preference='adm.dev.connection_log_enabled')
    opts.numbering('id', enabled=False, parameters={'format': '$YYYY$NNNNN', 'starting_value': 1})
    db = AsqueelDb(builder)
    try:
        item = db.table('invc.customer')
        assert set(item.columns) == {'id', 'state'}
        assert set(item.model.options) == {'retention', 'broadcast', 'archive', 'enabled_when', 'numbering_id'}
        assert item.model.options['numbering_id'].attributes['parameters']['format'] == '$YYYY$NNNNN'
        assert item.model.options['retention'].attributes['days'] == 60
        with pytest.raises(UnsupportedFeatureError):
            item.insert({'id': 1})
    finally:
        db.closeConnection()


@pytest.mark.parametrize('name,kwargs', [
    ('hierarchical', {}), ('counter', {}), ('relidx', {}),
    ('df', {}), ('fullUpd', {}), ('release', {}), ('sysrecords', {}),
])
def test_disabled_options_remain_data_and_generate_nothing(name, kwargs):
    builder, packages = source()
    table = packages.package('app').table('item')
    table.column('explicit', dtype='L')
    getattr(table.options(), name)(enabled=False, **kwargs)
    resolved = AsqueelDb(builder).model.table('app.item')
    assert set(resolved.columns) == {'explicit'}
    assert resolved['options'][name].attributes['enabled'] is False


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('qualified', [False, True])
def test_relative_index_contributes_to_existing_master_extension(reverse, qualified):
    builder, packages = source()
    pkg = packages.package('app')
    for name in (['detail', 'master_xtd', 'master'] if reverse else ['master', 'master_xtd', 'detail']):
        tbl = pkg.table(name, pkey='id', name_long=name)
        tbl.column('id', dtype='L')
        if name == 'detail':
            tbl.column('master_id', dtype='L').relation('app.master.id' if qualified else 'master.id')
            tbl.options().relidx('master_id')
    model = AsqueelDb(builder).model
    assert model.table('app.detail').columns['_relidx'].dtype == 'L'
    assert model.table('app.master_xtd').columns['app_detail_relidx'].dtype == 'L'


def test_native_invoice_example_builds_live_objects_with_its_targets(monkeypatch):
    example = Path(__file__).resolve().parents[1] / 'examples/model_grammar/configure.py'
    monkeypatch.setenv('INVC_STATE', 'IT')
    config = runpy.run_path(str(example))['source']()
    # The grammar example is deliberately partial. Supply only the target
    # columns it uses, with types from invc/model/{state,product}.py.
    invc = config.source.get_node('db.packages.invc')
    invc.table('state', pkey='code').column('code', size=':5')
    product = invc.table('product', pkey='id')
    product.options().sysFields(user_upd=False)
    product.column('description', size=':80')
    before = config.source.to_json()
    db = AsqueelDb(config)
    try:
        assert len(db.model.tables) == 12
        assert {'_asql_.counter', '_asql_.counter_block'} <= set(db.model.tables)
        assert db.table('adm.htmltemplate_atc').column('@maintable_id.id') is db.table('adm.htmltemplate').column('id')
        assert db.table('invc.invoice_row').column('@invoice_id.id') is db.table('invc.invoice').column('id')
        assert db.table('invc.product_type').column('hierarchical_description').dtype == 'T'
        assert config.source.to_json() == before
    finally:
        db.closeConnection()


def test_hierarchy_root_id_and_virtual_roots():
    builder, packages = source()
    pkg = packages.package('app')
    tree = pkg.table('tree', name_long='Tree')
    tree.options().sysFields()
    tree.options().hierarchical([{'name': 'code', 'unique': True}], root_id=True, virtual_roots=True,
                                caption_field='hierarchical_code')
    tree.column('code')
    tree = AsqueelDb(builder).model.table('app.tree')
    assert tree.columns['hierarchical_code'].attributes['unique'] is True
    assert tree.columns['_virtual_node'].dtype == 'B'
    assert tree.columns['root_id'].attributes['sql_value'] == 'substr(:hierarchical_pkey,1,22)'
    assert tree.column('@root_id.id').table.fullname == 'app.tree'


@pytest.mark.parametrize('option,value', [('linked_to', 'app.master'), ('depth', 3)])
def test_linked_hierarchy_and_legacy_variants(option, value):
    builder, packages = source()
    pkg = packages.package('app')
    tree = pkg.table('tree', name_long='Tree')
    tree.options().sysFields()
    tree.options().hierarchical('code', **{option: value})
    tree.column('code')
    master = pkg.table('master', name_long='Master')
    master.options().sysFields()
    if option == 'linked_to':
        model = AsqueelDb(builder).model
        assert model.table('app.tree').column('@master_id.id').table.fullname == 'app.master'
        assert model.table('app.master').column('root_tree_id').attributes['onInserting'] == 'insertLinkedHierarchicalRoot'
    else:
        with pytest.raises(UnsupportedFeatureError, match=f'app.tree: hierarchical {option} is not available'):
            AsqueelDb(builder).model


@pytest.mark.parametrize('kind', ['column', 'virtual', 'unknown', 'counter_scope'])
def test_structural_conflicts_fail_without_modifying_source(kind):
    builder, packages = source()
    table = packages.package('app').table('item')
    table.options().sysFields()
    if kind == 'column':
        table.column('__mod_ts', dtype='I')
    elif kind == 'virtual':
        table.column('__invalid_reasons')
    elif kind == 'unknown':
        table.options().hierarchical('missing')
    else:
        table.options().hierarchical()
        table.options().counter('another_id')
    before = builder.source.to_json()
    with pytest.raises(ValueError):
        AsqueelDb(builder)
    assert builder.source.to_json() == before


def test_sysfield_generation_does_not_treat_signature_defaults_as_explicit_overrides():
    builder, packages = source()
    table = packages.package('app').table('item')
    table.column('__syscode', name_long='Code')
    table.column('__ins_ts', name_long='Created')
    table.options().sysFields(syscode=True)
    db = AsqueelDb(builder)
    try:
        assert db.table('app.item').column('__syscode').attributes['unique'] is True
        assert db.table('app.item').column('__syscode').attributes['name_long'] == 'Code'
        assert db.table('app.item').column('__ins_ts').attributes['indexed'] is True
    finally:
        db.closeConnection()


@pytest.mark.parametrize('field', ['__ins_ts', '__mod_ts', '__del_ts'])
@pytest.mark.parametrize('indexed', [None, False, True], ids=['omitted', 'false', 'true'])
@pytest.mark.parametrize('extra_position', ['before', 'after'])
def test_sysfield_index_override_survives_other_columns(field, indexed, extra_position):
    builder = SqlBuilder()
    table = builder.source.db('demo', implementation='postgres').packages().package('app').table('item')
    table.options().sysFields()
    if extra_position == 'before':
        table.column('name')
    declared = table.column(field, **({} if indexed is None else {'indexed': indexed}))
    expected = True if indexed is None else indexed

    def check():
        before = builder.source.to_json()
        assert AsqueelDb(builder).model.table('app.item').column(field).attributes['indexed'] is expected
        physical = builder.render(mode='migration')['root']['schemas']['public']['tables']['app_item']
        assert any(field in i['attributes']['columns'] for i in physical['indexes'].values()) is expected
        assert builder.source.to_json() == before
        assert ('indexed' in declared.attr) is (indexed is not None)
        if indexed is not None:
            assert declared.attr['indexed'] is indexed

    check()
    if extra_position == 'after':
        table.column('name')
    check()


@pytest.mark.parametrize('name,kwargs', [('sysrecords', {'records': {'x': {}}}), ('release', {'handlers': {'1': 'upgrade'}})])
def test_deferred_families_stay_out_of_object_creation(name, kwargs):
    builder, packages = source()
    getattr(packages.package('app').table('item').options(), name)(**kwargs)
    with pytest.raises(UnsupportedFeatureError, match='deferred'):
        AsqueelDb(builder).model


def test_option_columns_indexes_and_foreign_keys_reach_physical_projection():
    builder, packages = source()
    pkg = packages.package('app')
    tree = pkg.table('tree')
    tree.options().sysFields()
    tree.options().hierarchical('code')
    tree.options().counter()
    tree.column('code')
    table = builder.render(mode='migration')['root']['schemas']['public']['tables']['app_tree']
    assert '_row_count' in table['columns']
    assert 'hierarchical_pkey' in table['columns']
    assert 'child_count' not in table['columns']
    assert '__protecting_reasons' not in table['columns']
    assert any(r['attributes']['columns'] == ['parent_id'] and r['attributes']['constraint_type'] == 'FOREIGN KEY'
               for r in table['relations'].values())
    assert table['indexes']


@pytest.mark.parametrize('explicit_first', [False, True])
def test_relation_default_provenance_is_specific_to_each_declaration(explicit_first):
    builder, packages = source()
    pkg = packages.package('app')
    pkg.table('master', pkey='id').column('id', dtype='L')
    detail = pkg.table('detail', pkey='id')
    detail.column('id', dtype='L')
    declarations = [('explicit_id', {'deferred': False}), ('omitted_id', {})]
    for name, kwargs in declarations if explicit_first else reversed(declarations):
        detail.column(name).relation('app.master.id', onDelete='setnull', **kwargs)
    before = builder.source.to_json()
    prepared = prepare_source(builder)
    relations = {node.parent_node.label: node.attr['deferred']
                 for _, node in prepared.source.query('#p,#n', deep=True)
                 if node.node_tag == 'relation'}
    assert relations == {'explicit_id': False, 'omitted_id': True}
    assert builder.source.to_json() == before


@pytest.mark.parametrize('objects', [False, True])
def test_package_types_precede_expansion_and_legacy_setnull_defaults(objects):
    builder, packages = source()
    pkg = packages.package('app')
    pkg.options().type('uuid', dtype='A', size='22')
    master = pkg.table('master')
    master.column('id', dtype='uuid')
    master.options().sysFields()
    detail = pkg.table('detail', pkey='id')
    detail.column('id', dtype='L')
    detail.column('master_id').relation('app.master.id', onDelete='setnull', onDuplicate='recursive')
    detail.column('other_id').relation('app.master.id', onDelete='setnull', deferred=False)
    db = AsqueelDb(builder) if objects else None
    try:
        model = db.model if db is not None else AsqueelDb(builder).model
        assert model.table('app.master').columns['id'].attributes['size'] == '22'
        relation = model.table('app.detail').relations.get_node('@master_id').attr['joiner']
        assert relation['deferred'] is True
        assert relation['onDuplicate'] == 'recursive'
        assert model.table('app.detail').relations.get_node('@other_id').attr['joiner']['deferred'] is False
    finally:
        if db is not None:
            db.closeConnection()


def test_expanding_options_does_not_connect_or_run_declared_hooks(monkeypatch):
    import psycopg
    def forbidden(*a, **k):
        pytest.fail('Object expansion must not connect')
    monkeypatch.setattr(psycopg, 'connect', forbidden)
    builder, packages = source()
    table = packages.package('app').table('item')
    table.options().sysFields()
    table.options().counter()
    db = AsqueelDb(builder)
    try:
        assert db.table('app.item').column('_row_count').attributes['onInserting'] == 'setRowCounter'
        assert db.table('app.item').model['options']['counter'] is not None
    finally:
        db.closeConnection()


def physical(model):
    return model.db.config.builder.render(mode='migration')
