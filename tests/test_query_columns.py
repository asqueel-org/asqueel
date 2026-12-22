"""Public result metadata. Same model and expectations as asqueel-js query-columns.test.js."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel._legacy_sql import projection_columns


def test_query_columns():
    config = SqlDatabaseConfig()
    root = config.source.db('metadata', implementation='sqlite')
    root.connection('main', database=':memory:')
    pkg = root.packages().package('app', sqlprefix=False)
    state = pkg.table('state', pkey='id')
    state.column('id', dtype='I')
    state.column('name', dtype='T', name_long='State name', name_short='State')
    city = pkg.table('city', pkey='id')
    city.column('id', dtype='I', name_long='Identifier')
    city.column('state', dtype='I').relation('app.state.id')
    city.aliasColumn('region', '@state.name', name_long='Region')
    owner = AsqueelDb(config)
    try:
        with owner.open() as db:
            table = db.table('app.city')
            projection = '$id, @state.name, @state.name AS StateName, $id AS "City ID", $id + 1 AS next_id'
            query = table.query(projection, order_by='$id')
            identifier = dict(name='id', dtype='I', source='app.city.id', name_long='Identifier', name_short=None)
            related = dict(name='_at_state_name', dtype='T', source='app.state.name',
                           name_long='State name', name_short='State')
            expected = [identifier, related, dict(related, name='StateName'), dict(identifier, name='City ID'),
                        dict(name='next_id', dtype=None, source=None, name_long=None, name_short=None)]
            # No physical tables exist yet.
            assert query.columns == expected
            assert table.query('$region AS area').columns == [dict(related, name='area', name_long='Region')]
            query.columns[0]['name'] = 'changed'
            assert query.columns == expected
            assert query.query('$StateName AS label').columns == [dict(related, name='label')]
            assert table.query('$id').union(table.query('$state')).columns == [
                dict(name='id', dtype='I', source=None, name_long=None, name_short=None)]
            db.execute('CREATE TABLE state(id integer, name text)').close()
            db.execute('CREATE TABLE city(id integer, state integer)').close()
            assert query.fetch() == []
            db.execute("INSERT INTO state VALUES (1, 'West')").close()
            db.execute('INSERT INTO city VALUES (1, 1), (2, NULL)').close()
            rows = query.fetch()
            assert [list(row.keys()) for row in rows] == [[c['name'] for c in expected]] * 2
            assert [list(row) for row in rows] == [[1, 'West', 'West', 1, 2], [2, None, None, 2, 3]]
            assert query.columns == expected
            db.commit()
    finally:
        owner.close()

def test_generated_names_respect_utf8_and_reserved_suffixes():
    def aliases(names):
        values = {f"x{i}": name for i, name in enumerate(names)}
        sql = ",".join("$" + key for key in values)
        return [col.split(" AS ")[1] for col in projection_columns(sql, str, values)]

    prefix = "_at_" + "a" * 55
    short = prefix + "éé"
    long = prefix + "ééé"
    assert len(short.encode()) == 63
    assert aliases([short, long]) == [short, prefix + "_01"]
    common = "b" * 60
    names = [common + f"_{i:03d}" for i in range(255)]
    results = aliases(names)
    assert results == [common + f"_{i:02x}" for i in range(1, 256)]
    with pytest.raises(ValueError, match="No free suffix"):
        aliases(names + [common + "_zzz"])


@pytest.mark.parametrize('alias', [
    'a$$b', '$id', '@missing.name', 'città "AS" $missing', 'x  as  y , z',
    '#THIS.id', '#ENV(x)', 'x, #TEMPLATE($id)', ':value', 'a "quoted" $id',
])
def test_literal_projection_alias(alias):
    config = SqlDatabaseConfig()
    root = config.source.db('quoted', implementation='sqlite')
    root.connection('main', database=':memory:')
    pkg = root.packages().package('app', sqlprefix=False)
    state = pkg.table('state', pkey='id')
    state.column('id', dtype='I')
    state.column('name', dtype='T')
    city = pkg.table('city', pkey='id')
    city.column('id', dtype='I', name_long='Identifier')
    city.column('state', dtype='I').relation('app.state.id')
    owner = AsqueelDb(config)
    try:
        with owner.open() as db:
            db.execute('CREATE TABLE state(id integer, name text)').close()
            db.execute('CREATE TABLE city(id integer, state integer)').close()
            db.execute("INSERT INTO state VALUES (1, 'West')").close()
            db.execute('INSERT INTO city VALUES (42, 1)').close()
            db.commit()
            table = db.table('app.city')
            quoted = alias.replace('"', '""')
            columns = f'$id as "{quoted}", @state.name AS region, CAST($id AS TEXT) AS label'
            query = table.query(columns)
            assert query.columns[0] == dict(name=alias, dtype='I', source='app.city.id',
                                            name_long='Identifier', name_short=None)
            assert f'AS "{quoted}"' in query.sqltext
            for selection in (query, query.union(table.query(columns))):
                assert [c['name'] for c in selection.columns] == [alias, 'region', 'label']
                row, = selection.fetch()
                assert list(row.keys()) == [alias, 'region', 'label']
                assert list(row) == [42, 'West', '42']
    finally:
        owner.close()
