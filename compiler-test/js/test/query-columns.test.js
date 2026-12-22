// Same model and expectations as Python tests/test_query_columns.py.
import test from 'node:test';
import assert from 'node:assert/strict';
import {defineModel} from '@asqueel/asqueel-js';
import {nativeSQLite, readOptions} from './native-sqlite.js';

function metadata(root) {
    const pkg = root.db({name: 'metadata', implementation: 'sqlite'}).packages().package({name: 'app', sqlschema: 'main', sqlprefix: false});
    const state = pkg.table({name: 'state', pkey: 'id'});
    state.column({name: 'id', dtype: 'I'});
    state.column({name: 'name', dtype: 'T', name_long: 'State name', name_short: 'State'});
    const city = pkg.table({name: 'city', pkey: 'id'});
    city.column({name: 'id', dtype: 'I', name_long: 'Identifier'});
    city.column({name: 'state', dtype: 'I'}).relation({related_column: 'app.state.id'});
    city.aliasColumn({name: 'region', relation_path: '@state.name', name_long: 'Region'});
}

test('query.columns describes the ordered result before fetch', async () => {
    const adapter = nativeSQLite();
    try {
        const table = defineModel(metadata).queries(adapter, readOptions).table('app.city');
        const columns = '$id, @state.name, @state.name AS StateName, $id AS "City ID", $id + 1 AS next_id';
        const query = table.query({columns, order_by: '$id'});
        const identifier = {name: 'id', dtype: 'I', source: 'app.city.id', name_long: 'Identifier', name_short: null};
        const related = {name: '_at_state_name', dtype: 'T', source: 'app.state.name', name_long: 'State name', name_short: 'State'};
        const expected = [identifier, related, {...related, name: 'StateName'}, {...identifier, name: 'City ID'},
            {name: 'next_id', dtype: null, source: null, name_long: null, name_short: null}];
        // No physical tables exist yet.
        assert.deepEqual(query.columns, expected);
        assert.deepEqual(table.query('$region AS area').columns, [{...related, name: 'area', name_long: 'Region'}]);
        query.columns[0].name = 'changed';
        assert.deepEqual(query.columns, expected);
        assert.deepEqual(query.query('$StateName AS label').columns, [{...related, name: 'label'}]);
        assert.deepEqual(table.query('$id').union(table.query('$state')).columns,
            [{name: 'id', dtype: 'I', source: null, name_long: null, name_short: null}]);
        await adapter.execute('CREATE TABLE state(id integer, name text)');
        await adapter.execute('CREATE TABLE city(id integer, state integer)');
        assert.deepEqual(await query.fetch(), []);
        await adapter.execute("INSERT INTO state VALUES (1, 'West')");
        await adapter.execute('INSERT INTO city VALUES (1, 1), (2, NULL)');
        const rows = await query.fetch();
        assert.deepEqual(rows.map(Object.keys), rows.map(() => expected.map(c => c.name)));
        assert.deepEqual(rows.map(Object.values), [[1, 'West', 'West', 1, 2], [2, null, null, 2, 3]]);
        assert.deepEqual(query.columns, expected);
    } finally { await adapter.close(); }
});

test('relation names distinguish each hop, explicit aliases and physical fields', async () => {
    const adapter = nativeSQLite();
    try {
        const model = defineModel(root => {
            const pkg = root.db({name: 'names', implementation: 'sqlite'}).packages()
                .package({name: 'invc', sqlschema: 'main', sqlprefix: false});
            const state = pkg.table({name: 'state', pkey: 'code'});
            state.column({name: 'code', dtype: 'T'});
            state.column({name: 'name', dtype: 'T'});
            state.column({name: 'parent', dtype: 'T'}).relation({related_column: 'invc.state.code'});
            const customer = pkg.table({name: 'customer', pkey: 'id'});
            customer.column({name: 'id', dtype: 'I'});
            customer.column({name: 'state', dtype: 'T'}).relation({related_column: 'invc.state.code'});
            customer.column({name: '_state_name', dtype: 'T'});
        });
        const table = model.queries(adapter, readOptions).table('invc.customer');
        const query = table.query({columns: '$_state_name,@state.name,@state.name AS state_name,@state.@parent.name', order_by: '$id'});
        const names = ['_state_name', '_at_state_name', 'state_name', '_at_state_at_parent_name'];
        assert.deepEqual(query.columns.map(c => c.name), names);
        assert.match(query.compiled.sql, /"t1"\."name" AS "_at_state_name"/);
        assert.match(query.compiled.sql, /"t1"\."name" AS state_name/);
        await adapter.execute('CREATE TABLE state(code text, name text, parent text)');
        await adapter.execute('CREATE TABLE customer(id integer, state text, _state_name text)');
        await adapter.execute("INSERT INTO state VALUES ('AU','Australia',NULL), ('VIC','Victoria','AU')");
        await adapter.execute("INSERT INTO customer VALUES (1,'VIC','local'), (2,NULL,'unknown')");
        const rows = await query.fetch();
        assert.deepEqual(rows.map(Object.keys), [names, names]);
        assert.deepEqual(rows.map(Object.values), [['local', 'Victoria', 'Victoria', 'Australia'], ['unknown', null, null, null]]);
        assert.deepEqual((await query.query('$_at_state_name').fetch()).map(Object.values), [['Victoria'], [null]]);
    } finally { await adapter.close(); }
});
