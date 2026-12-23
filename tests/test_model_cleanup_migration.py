"""Model cleanup, Phase 5: the migration structure is rendered from the source by a RendererBase renderer."""
import importlib

from genro_builders.renderer import RendererBase
import pytest

import asqueel
from asqueel import AsqueelDb, SqlBuilder, SqlMigrationRenderer
from tests.model_cleanup_support import application_structure, example_sources, golden, invoice_key_contract, normalized


def physical_names(structure):
    return {schema: {table: list(item['columns']) for table, item in data['tables'].items()}
            for schema, data in structure['root']['schemas'].items()}


def sqlname_recipe():
    builder = SqlBuilder()
    table = (builder.source.db('x').packages().package('s', sqlschema='phys_s', sqlprefix=False)
             .tables().table('t', pkey='id', sqlname='phys_t'))
    columns = table.columns()
    columns.column('id', dtype='I')
    columns.column('name', dtype='A', size='0:20', sqlname='phys_name')
    return builder


def test_sqlname_is_always_applied():
    structure = sqlname_recipe().render(mode='migration')
    assert physical_names(structure) == {'phys_s': {'phys_t': ['id', 'phys_name']}}


def test_the_live_objects_agree_with_the_structure():
    table = AsqueelDb(sqlname_recipe()).model.table('s.t')
    assert (table.sqlschema, table.sqlname, table.columns['name'].sqlname) == ('phys_s', 'phys_t', 'phys_name')


@pytest.mark.parametrize('label', ['test_invoice_pg', 'two_schemas', 'sqlite'])
def test_the_examples_keep_their_migration_structure(label):
    db = AsqueelDb(example_sources()[label])
    try:
        actual = normalized(db.config.builder.render(mode='migration'))
        expected = golden(label, 'migration')
        if label == 'test_invoice_pg':
            actual = application_structure(actual)
            expected = invoice_key_contract(expected)
        assert actual == expected
    finally:
        db.closeConnection()


def test_the_migration_renderer_is_a_builders_renderer():
    assert RendererBase in SqlMigrationRenderer.__mro__
    assert type(SqlBuilder().get_renderer('migration')) is SqlMigrationRenderer


def test_the_projection_through_live_objects_is_gone():
    assert not hasattr(asqueel, 'to_physical_builder')
    for module in ('asqueel.projection', 'asqueel.object_tree_projection'):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(module)


def test_index_opclasses_follow_physical_column_names():
    builder = sqlname_recipe()
    table = builder.source['db.packages.s.tables.t']
    table.index(columns={'name': None, 'id': 'DESC'}, opclasses={'name': 'text_pattern_ops'})
    structure = builder.render(mode='migration')
    table = structure['root']['schemas']['phys_s']['tables']['phys_t']
    index, = table['indexes'].values()
    assert index['attributes']['columns'] == {'phys_name': None, 'id': 'DESC'}
    assert index['attributes']['opclasses'] == {'phys_name': 'text_pattern_ops'}


def test_opclass_requires_an_indexed_key():
    builder = sqlname_recipe()
    builder.source['db.packages.s.tables.t'].index(columns='id', opclasses={'name': 'text_pattern_ops'})
    with pytest.raises(ValueError, match='opclasses'):
        builder.render(mode='migration')
