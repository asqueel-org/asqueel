"""Model cleanup, Phase 4: dynamic columns live in virtual_columns as legacy; physical columns on the table."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.package_layout_support import write_layout

CUSTOMER = '''
class Table:
    def config_db(self, pkg):
        customer = pkg.table('customer', pkey='id')
        customer.column('id', dtype='serial')
        customer.column('code')
        customer.column('year', dtype='L')

    def formulaColumn_loud(self):
        return dict(name='loud', sql_formula='upper($code)', dtype='T')

    def formulaColumn_scaled(self):
        return dict(name='scaled', sql_formula=f"$year * {self.db.currentEnv.get('factor', 1)}", dtype='L')
'''


def database(tmp_path, source=CUSTOMER):
    config = SqlDatabaseConfig()
    root = config.source.db('live', implementation='sqlite')
    root.connection('main', database=':memory:')
    pkg = root.packages().package(
        'app', sqlschema='main', sqlprefix=False, path=write_layout(tmp_path / 'app', customer=source))
    doc = pkg.table('doc', pkey='identity')
    doc.column('code')
    doc.column('year', dtype='L')
    doc.compositeColumn('identity', columns='code,year')
    return AsqueelDb(config)


def test_a_dynamic_column_is_one_object_inside_virtual_columns(tmp_path):
    table = database(tmp_path).model.table('app.customer')
    first = table.column('loud')
    assert table.column('loud') is first
    assert table.virtual_columns['loud'] is first
    assert table.dynamic_columns['loud'] is first


def test_dynamic_columns_are_rebuilt_with_a_new_environment(tmp_path):
    db = database(tmp_path)
    table = db.model.table('app.customer')
    db.currentEnv['factor'] = 2
    first = table.column('scaled')
    assert '2' in first.attributes['sql_formula']
    db.clearCurrentEnv()
    db.currentEnv['factor'] = 5
    second = table.column('scaled')
    assert second is not first
    assert '5' in second.attributes['sql_formula']


def test_physical_columns_are_read_from_the_table(tmp_path):
    model = database(tmp_path).model
    assert not hasattr(model, 'physical_columns')
    assert list(model.table('app.doc').physical_columns('identity')) == ['code', 'year']
    assert list(model.table('app.customer').physical_columns('id')) == ['id']


def test_membership_ignores_case_as_lookup_does():
    config = SqlDatabaseConfig()
    root = config.source.db('case', implementation='sqlite')
    root.connection('main', database=':memory:')
    item = root.packages().package('app', sqlschema='main', sqlprefix=False).table('item', pkey='id')
    item.options().sysFields()
    item.column('fullName')
    table = AsqueelDb(config).model.table('app.item')
    assert 'fullname' in table.columns and 'fullName' in table.columns
    assert 'sysfields' in table.options and 'sysFields' in table.options
    assert None not in table.columns


def test_mixed_case_dynamic_formula_uses_lookup_key_after_environment_change(tmp_path):
    db = database(tmp_path, CUSTOMER.replace("name='scaled'", "name='DynamicScale'"))
    try:
        table = db.model.table('app.customer')
        for factor in (2, 5):
            db.currentEnv = {'factor': factor}
            assert table.dynamic_columns['dynamicscale'] is table.column('DynamicScale')
            assert table.column('dynamicscale').name == 'DynamicScale'
            for field in ('$dynamicscale', '$DynamicScale'):
                plan = db.compiler.select('app.customer', columns=field)
                assert f'* {factor}' in plan.sql
    finally:
        db.close()


@pytest.mark.parametrize(('attributes', 'error'), [
    ({'var_kwargs': 1}, TypeError),
    ({'var_kwargs': {'bad-key': 1}}, ValueError),
    ({'var_bad-name': 1}, ValueError),
])
def test_invalid_dynamic_bindings_rejected_before_compilation(tmp_path, attributes, error):
    source = CUSTOMER.replace("        customer.column('year', dtype='L')", f"""
        customer.column('year', dtype='L')
        customer.formulaColumn('invalid', sql_formula=True)

    def sql_formula_invalid(self, attrs):
        attrs.update({attributes!r})
        return '$code'
    """)
    db = database(tmp_path, source)
    try:
        with pytest.raises(error, match='var_kwargs|formula parameter'):
            db.compiler.select('app.customer', columns='$invalid')
    finally:
        db.close()
