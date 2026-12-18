"""Store requests must never silently select the current database."""
import json

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig, UnsupportedFeatureError
from asqueel.application_table import SqlQuery
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db


def declare(pkg):
    parent = pkg.table('parent', pkey='id')
    parent.column('id', dtype='L')
    child = pkg.table('child', pkey='id')
    child.column('id', dtype='L')
    child.column('route')
    child.column('local_id', dtype='L').relation('app.parent.id', relation_name='locals')
    child.column('fixed_id', dtype='L').relation(
        'app.parent.id', relation_name='fixed', storename='branch')
    child.column('dynamic_id', dtype='L').relation(
        'app.parent.id', relation_name='dynamic', storefield='route')
    child.column('profile_id', dtype='L', unique=True).relation(
        'app.parent.id', relation_name='profile', one_one=True, storename='branch')
    child.column('root_id', dtype='L').relation(
        'app.parent.id', relation_name='roots', storefield=False)
    child.column('bad_id', dtype='L').relation(
        'app.parent.id', relation_name='bad', storefield='missing')


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        db.table('app.parent').sql_insert(dict(id=1))
        db.table('app.child').sql_insert(dict(id=2, route='_main_db', local_id=1,
                                              fixed_id=1, dynamic_id=1, profile_id=1,
                                              root_id=1, bad_id=1))
        db.commit()
        yield db


def output(db, table='child', key=2, **kwargs):
    return db.table('app.' + table).record(key, **kwargs).output(
        'bag', resolver_one='relOneResolver', resolver_many='relManyResolver')


def no_sql(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('A blocked store reached the database')
    monkeypatch.setattr(SqlQuery, '_fetchall', unexpected)


def test_refuse_non_root_before_query(db, monkeypatch):
    no_sql(monkeypatch)
    for store in ('main', 'branch', '*', 'east,west', True):
        for option in ('_storename', 'storename'):
            with pytest.raises(UnsupportedFeatureError, match='store'):
                output(db, **{option: store})
    with pytest.raises(ValueError, match='only one'):
        output(db, storename='a', _storename='b')


def test_fixed_store_remains_serializable_and_blocked_in_both_directions(db, monkeypatch):
    child = output(db)
    parent = output(db, 'parent', 1)
    no_sql(monkeypatch)
    attrs = {n['label']: n['attr'] for n in json.loads(child.to_json(typed=False))}
    assert attrs['@fixed_id']['_storename'] == 'branch'
    assert attrs['@dynamic_id']['_storefield'] == 'route'
    assert attrs['@root_id']['_storefield'] is False
    for bag, label in ((child, '@fixed_id'), (parent, '@fixed'), (parent, '@profile')):
        node = bag.get_node(label)
        assert node.attr['_storename'] == 'branch'
        node.set_attr(_storename='_main_db', _storefield=False)
        with pytest.raises(UnsupportedFeatureError, match='branch'):
            node.value
    with pytest.raises(ValueError, match='storefield'):
        child['@bad_id']


def test_storefield_rechecked_before_cache_and_propagated(db, monkeypatch):
    child = output(db)
    parent = child['@dynamic_id']
    rows = parent['@locals']
    assert rows.get_node('2').attr['_storename'] == '_main_db'
    assert rows['2'].get_node('@local_id').attr['_storename'] == '_main_db'
    child.get_node('@dynamic_id').set_attr(_storefield=False)
    child['route'] = 'another'
    no_sql(monkeypatch)
    with pytest.raises(UnsupportedFeatureError, match='another'):
        child['@dynamic_id']
    child['route'] = '_main_db'
    assert child['@dynamic_id'] is parent
    with db.tempEnv(storename='another'):
        for bag, name in ((child, '@dynamic_id'), (parent, '@locals'), (rows, '2')):
            with pytest.raises(UnsupportedFeatureError, match='another'):
                bag[name]


def test_root_aliases_and_disabled_inheritance(db):
    for option in (dict(_storename=False), dict(storename='_main_db')):
        child = output(db, **option)
        assert child['@local_id']['id'] == 1
        assert child['@root_id']['@locals']['2'].get_node('@local_id').attr['_storename'] is False
    with db.tempEnv(storename='_main_db'):
        assert output(db).get_node('@local_id').attr['_storename'] == '_main_db'


def test_package_store_and_named_target(tmp_path):
    source = SqlDatabaseConfig()
    root = source.source.db('stores', implementation='sqlite')
    root.connection('main', database=str(tmp_path / 'root.sqlite'))
    root.connection('branch', database=str(tmp_path / 'branch.sqlite'))
    pkg = root.packages().package('app', sqlschema='main', sqlprefix=False, storename='branch')
    declare(pkg)
    shared = AsqueelDb(source)
    db = shared.open()
    try:
        db.migrate()
        db.table('app.parent').sql_insert(dict(id=1))
        db.commit()
        with pytest.raises(UnsupportedFeatureError, match='branch'):
            output(db, 'parent', 1)
        parent = output(db, 'parent', 1, _storename=False)
        assert parent['id'] == 1
        with db.tempEnv(connectionName='branch'):
            with pytest.raises(UnsupportedFeatureError):
                parent['@locals']
            with pytest.raises(UnsupportedFeatureError):
                output(db, 'parent', 1, _storename='_main_db')
        assert not (tmp_path / 'branch.sqlite').exists()
    finally:
        shared.close()


def test_reverse_storefield_rechecks_child_store(db):
    children = db.table('app.child')
    children.sql_insert([dict(id=3, dynamic_id=1, route='branch'),
                         dict(id=4, dynamic_id=1, route=None)])
    db.commit()
    rows = output(db, 'parent', 1)['@dynamic']
    assert list(rows.keys()) == ['2', '4']
    children.sql_update(dict(id=2, route='branch'))
    db.commit()
    assert not rows['2']


def test_custom_filter_cannot_bypass_store_routing(db, monkeypatch):
    rec = db.table('app.parent').record(1)
    rec.setJoinCondition('app.child.local_id', 'app.parent.id', '@fixed_id.id > 0')
    parent = rec.output('bag')
    no_sql(monkeypatch)
    with pytest.raises(UnsupportedFeatureError, match='store'):
        parent['@locals']
