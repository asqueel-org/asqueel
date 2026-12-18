"""Correlated reads must obey the same store boundary as inline joins."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig, UnsupportedFeatureError


@pytest.fixture(params=['sqlite', 'postgres'])
def parent(request):
    config = SqlDatabaseConfig()
    packages = config.source.db('stores', implementation=request.param).packages()
    app = packages.package('app')
    owner = app.table('owner', pkey='id')
    owner.column('id', dtype='L')
    child = app.table('child', pkey='id')
    child.column('id', dtype='L')
    child.column('route')
    child.column('fixed_id', dtype='L').relation(
        'app.owner.id', relation_name='fixed', storename='branch')
    child.column('dynamic_id', dtype='L').relation(
        'app.owner.id', relation_name='dynamic', storefield='route')
    owner.virtualRelation('subset', relation='@fixed', condition='$id>0')
    owner.virtualRelation('nested', relation='@subset', condition='$id<10')
    remote = packages.package('remote', storename='branch').table('item', pkey='id')
    remote.column('id', dtype='L')
    remote.column('owner_id', dtype='L').relation('app.owner.id', relation_name='remote_items')
    remote.column('root_id', dtype='L').relation(
        'app.owner.id', relation_name='root_items', storefield=False)
    owner.virtualRelation('direct', table='remote.item',
                          condition='$owner_id=:var_owner', var_owner='$id')
    db = AsqueelDb(config)
    try:
        yield db.table('app.owner')
    finally:
        db.close()


@pytest.mark.parametrize('name', ['fixed', 'dynamic', 'nested', 'remote_items', 'direct'])
def test_nonlocal_many_read_is_rejected_before_execution(parent, name):
    if parent.db.adapter.dialect == 'postgres':
        with pytest.raises(UnsupportedFeatureError, match='store'):
            _ = parent.query(f'@{name}.last($id).id AS chosen').sqltext
    for query in (
        parent.query('$id', where=f'@{name}.exists()'),
        parent.query(f'@{name}.sum($id) AS total'),
        parent.query(f'@{name}.aggr(count() AS n, sum($id) AS total)'),
        parent.query('$id', order_by=f'@{name}.count() DESC', limit=2),
    ):
        with pytest.raises(UnsupportedFeatureError, match='store'):
            _ = query.sqltext


def test_explicit_root_store_overrides_package(parent):
    sql = parent.query('@root_items.count() AS n', where='@root_items.exists()').sqltext
    assert 'EXISTS' in sql and 'COUNT(' in sql.upper()
