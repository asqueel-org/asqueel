"""Grammar cleanup, Phase 1: table options carry the legacy sysFields names; md5, audit and useProtectionTag are out."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db

RENAMED = {
    'sys_fields': 'sysFields', 'auto_counter': 'counter', 'relative_index': 'relidx',
}
REMOVED = ['md5', 'audit', 'useProtectionTag',
           'record_hash', 'protection', 'reset', 'df', 'dynamic_fields', 'full_update', 'system_records',
           'fullUpd', 'release', 'sysrecords', 'archive', 'retention', 'broadcast', 'enabled_when']


def table():
    config = SqlDatabaseConfig()
    root = config.source.db('names', implementation='sqlite')
    root.connection('main', database=':memory:')
    pkg = root.packages().package('app', sqlschema='main', sqlprefix=False)
    return config, pkg.table('item', pkey='id')


@pytest.mark.parametrize('old', sorted(RENAMED))
def test_the_old_option_name_is_outside_the_grammar(old):
    _, item = table()
    with pytest.raises(AttributeError, match=f"'{old}'"):
        getattr(item.options(), old)()


@pytest.mark.parametrize('name', REMOVED)
def test_the_removed_option_is_outside_the_grammar(name):
    _, item = table()
    with pytest.raises(AttributeError, match=f"'{name}'"):
        getattr(item.options(), name)()


def test_attachments_is_a_declared_table_option():
    config, item = table()
    assert 'attachments' in config.table_options
    assert item.options().attachments(download=True).get_attr('download') is True


def test_the_legacy_names_are_the_option_keys_of_the_live_table():
    config, item = table()
    options = item.options()
    options.sysFields()
    options.counter()
    item.column('code')
    live = AsqueelDb(config).model.table('app.item')
    assert set(live.options) == {'sysFields', 'counter'}


def test_sysfields_expands_the_same_system_columns():
    config, item = table()
    item.options().sysFields()
    item.column('code')
    live = AsqueelDb(config).model.table('app.item')
    assert sorted(live.columns) == ['__del_ts', '__ins_ts', '__ins_user', '__mod_ts', '__mod_user', 'code', 'id']


def ranked(package):
    item = package.table('item', name_long='Item')
    item.options().sysFields()
    item.options().counter(scope='scope')
    item.column('scope')


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_counter_still_executes_on_write(implementation, tmp_path):
    with migrated_db(implementation, tmp_path, ranked) as db:
        item = db.table('app.item')
        item.insert({'scope': 'a'})
        assert item.insert({'scope': 'a'})['_row_count'] == 2


def test_column_has_no_dynamic_field_declaration():
    _, item = table()
    with pytest.raises(AttributeError, match="'df'"):
        item.column('data', dtype='X').df(source='app.template.fields')


def test_exported_option_grammar(tmp_path):
    import json

    path = tmp_path / 'grammar.json'
    SqlDatabaseConfig.to_grammar(str(path))
    elements = json.loads(path.read_text())['elements']
    assert 'df' not in elements
    assert {key for key, spec in elements.items() if 'options' in (spec['parent_tags'] or '')} == {
        'sysFields', 'counter', 'relidx', 'hierarchical', 'numbering', 'attachments',
        'type', 'requires', 'driver', 'cachedFetch', 'fullTextCatalog', 'fullText',
        'embeddingProfile', 'embedding',
    }
