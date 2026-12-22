import assert from 'node:assert/strict';
import fs from 'node:fs';
import {defineModel} from '@asqueel/asqueel-js';
import {nativeSQLite} from './native-sqlite.js';
import {rustRaw} from '@asqueel/asqueel-js/rust';

const pg = process.env.PARITY_BACKEND === 'postgres';
const model = defineModel(root => {
    const pkg = root.db({name: 'sales', implementation: pg ? 'postgres' : 'sqlite'}).packages()
        .package({name: 'app', sqlprefix: false, sqlschema: pg ? 'public' : 'main'});
    const customer = pkg.table({name: 'customer', pkey: 'id'});
    customer.column({name: 'id', dtype: 'L'});
    customer.column({name: 'name', dtype: 'T'});
    customer.virtualRelation({name: 'large', relation: '@invoices', condition: '$amount>130'});
    const invoice = pkg.table({name: 'invoice', pkey: 'id'});
    invoice.column({name: 'id', dtype: 'L'});
    invoice.column({name: 'customer_id', dtype: 'L'})
        .relation({related_column: 'app.customer.id', relation_name: 'invoices'});
    invoice.column({name: 'amount', dtype: 'L'});
    invoice.formulaColumn({name: 'double_amount', sql_formula: '$amount * 2', dtype: 'L'});
});

const adapter = pg
    ? await (await import('@asqueel/asqueel-js/adapters/postgres')).openNodePostgres({
        connectionString: process.env.PARITY_DSN
    })
    : nativeSQLite();
const fixture = new URL('../../asqueel-rs/bindings/parity/fixture.sql', import.meta.url);
try {
    if (!pg) await adapter.execute(fs.readFileSync(fixture, 'utf8'));
    const db = model.queries(adapter, {readCompiler: rustRaw});
    const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
    const results = [];
    for (const {table, ...options} of cases) {
        const before = db.readCompiler.nativeCalls;
        const q = db.table(table).query(options);
        assert.equal(db.readCompiler.nativeCalls, before + 1);
        const rows = await q.fetch();
        assert.equal(db.readCompiler.nativeCalls, before + 1);
        const names = Object.keys(rows[0]);
        results.push({sql: q.compiled.sql, params: q.compiled.params,
            names, rows: rows.map(row => names.map(k => row[k])), columns: q.columns});
    }
    const calls = db.readCompiler.nativeCalls;
    assert.throws(() => db.table('app.customer').query('$missing'), /missing/i);
    const base = db.table('app.customer').query({columns: '$id', where: '$id>:cut', sqlparams: {cut: 1}});
    const recent = base.cte('recent');
    const both = recent.unionAll(recent).query({columns: '$id', order_by: '$id'});
    assert.deepEqual((await both.fetch()).map(r => r.id), [2, 2, 3, 3]);
    assert.equal(await both.count(), 4);
    assert.equal(calls, cases.length);
    assert.throws(() => model.queries(adapter, {readCompiler: null}), /compiler factory/);
    const all = db.table('app.customer').query('$id');
    assert.match(all.compile({}, true).sql, /COUNT\s*\(/i);
    assert.equal(await all.count(), 3);
    const originalAddon = process.env.ASQUEEL_RAW_ADDON;
    try {
        process.env.ASQUEEL_RAW_ADDON = '/missing/asqueel/raw.node';
        assert.throws(() => model.queries(adapter, {readCompiler: rustRaw}), /Cannot find module/);
    } finally {
        if (originalAddon == null) delete process.env.ASQUEEL_RAW_ADDON;
        else process.env.ASQUEEL_RAW_ADDON = originalAddon;
    }
    const txRows = await db.transaction(tx => tx.table('app.customer').query({
        columns: '$id,@invoices.count() AS n', order_by: '$id'
    }).fetch());
    assert.deepEqual(txRows.map(r => r.n), pg ? ['2', '1', '0'] : [2, 1, 0]);
    if (pg) {
        await assert.rejects(db.transaction(tx => tx.table('app.customer').query({
            columns: '$id', where: '1 / 0 = 1'
        }).fetch()), /division by zero/);
        assert.equal(await db.transaction(tx => tx.table('app.customer').query('$id').count()), 3);
    }
    console.log(JSON.stringify({calls, results}));
} finally {
    await adapter.close();
}
