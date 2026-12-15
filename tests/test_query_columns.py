"""Public result metadata. Same model and expectations as asqueel-js query-columns.test.js."""
from asqueel import AsqueelDb, SqlDatabaseConfig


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
            related = dict(name='_state_name', dtype='T', source='app.state.name',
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
