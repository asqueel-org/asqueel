// Composed reads: each case compares asqueel-js with hand-written SQL on the same rows.
// Port of tests/test_composed_reads_backends.py of Python Asqueel 0.10.0 (SQLite cases).
// The reference SQL uses the portable form SELECT * FROM (...) UNION SELECT * FROM (...).
// Rows without ORDER BY are compared as multisets.
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {defineModel} from '@asqueel/asqueel-js';
import {nativeSQLite, readOptions} from './native-sqlite.js';

const SET_OPERATIONS = [['union', 'UNION'], ['unionAll', 'UNION ALL'], ['intersect', 'INTERSECT'], ['except', 'EXCEPT']];
const TABLES = {
    region: 'id integer, name text',
    customer: 'id integer, region_id integer, name text',
    supplier: 'id integer, name text',
    invoice: 'id integer, who integer, vendor integer, total integer',
    line: 'id integer, invoice_id integer, qty integer',
};
const ROWS = {
    region: "(1,'West'),(2,'East')",
    customer: "(1,1,'Ada'),(2,2,'Bea'),(3,1,'Cal'),(4,NULL,'Dan')",
    supplier: "(1,'Vendor'),(2,'Firm')",
    invoice: '(10,1,1,100),(11,1,2,50),(12,2,1,70),(13,NULL,2,30),(14,3,NULL,20)',
    line: '(100,10,5),(101,10,1),(102,12,7),(103,13,2),(104,NULL,9),(105,14,4)',
};
// Customer of each line through its invoice: 1, 1, 2, NULL, NULL, 3.
const LINE_CUSTOMER = 'SELECT i.who AS c FROM line l LEFT JOIN invoice i ON i.id = l.invoice_id';

function composed(root) {
    const pkg = root.db({name: 'composed', implementation: 'sqlite'}).packages().package({name: 'app', sqlschema: 'main', sqlprefix: false});
    const region = pkg.table({name: 'region', pkey: 'id'});
    region.column({name: 'id', dtype: 'I'});
    region.column({name: 'name', dtype: 'T'});
    const customer = pkg.table({name: 'customer', pkey: 'id'});
    customer.column({name: 'id', dtype: 'I'});
    customer.column({name: 'region_id', dtype: 'I'}).relation({related_column: 'app.region.id'});
    customer.column({name: 'name', dtype: 'T'});
    for (const [name, expression] of [['n_invoices', 'count(*)'], ['invoiced', 'sum($total)']])
        customer.formulaColumn({name, dtype: 'L', select: {table: 'app.invoice', columns: expression, where: '$who=#THIS.id'}});
    const supplier = pkg.table({name: 'supplier', pkey: 'id'});
    supplier.column({name: 'id', dtype: 'I'});
    supplier.column({name: 'name', dtype: 'T'});
    const invoice = pkg.table({name: 'invoice', pkey: 'id'});
    invoice.column({name: 'id', dtype: 'I'});
    invoice.column({name: 'who', dtype: 'I'}).relation({related_column: 'app.customer.id'});
    invoice.column({name: 'vendor', dtype: 'I'}).relation({related_column: 'app.supplier.id'});
    invoice.column({name: 'total', dtype: 'I'});
    const line = pkg.table({name: 'line', pkey: 'id'});
    line.column({name: 'id', dtype: 'I'});
    line.column({name: 'invoice_id', dtype: 'I'}).relation({related_column: 'app.invoice.id'});
    line.column({name: 'qty', dtype: 'I'});
}

async function session() {
    const adapter = nativeSQLite();
    for (const [name, columns] of Object.entries(TABLES)) {
        await adapter.execute(`CREATE TABLE ${name}(${columns})`);
        await adapter.execute(`INSERT INTO ${name} VALUES ${ROWS[name]}`);
    }
    return {adapter, db: defineModel(composed).queries(adapter, readOptions)};
}

const values = rows => rows.map(row => Object.values(row));
const multiset = rows => values(rows).map(row => JSON.stringify(row)).sort();
const billed = db => db.table('app.invoice').query('$who AS c');
const buyers = db => db.table('app.line').query('@invoice_id.who AS b');

function composedTest(name, body) {
    test(`composed read: ${name}`, async () => {
        const {adapter, db} = await session();
        try { await body(db, sql => adapter.query(sql, {})); } finally { await adapter.close(); }
    });
}

for (const [method, operator] of SET_OPERATIONS) composedTest(`set operator ${method} keeps multiplicity and NULL values`, async (db, rows) => {
    const query = billed(db)[method](buyers(db));
    const expected = await rows(`SELECT * FROM (SELECT who AS c FROM invoice) AS a ${operator} SELECT * FROM (${LINE_CUSTOMER}) AS b`);
    assert.deepEqual(multiset(await query.fetch()), multiset(expected));
    assert.equal(await query.count(), expected.length);
});

composedTest('nested set operations follow the grouping of the calls', async (db, rows) => {
    const small = db.table('app.invoice').query({columns: '$who AS c', where: '$total<:t', sqlparams: {t: 60}});
    const query = billed(db).unionAll(buyers(db)).union(small).intersect(billed(db));
    const expected = await rows('SELECT * FROM ('
        + '  SELECT * FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a'
        + `   UNION ALL SELECT * FROM (${LINE_CUSTOMER}) AS b) AS ab`
        + '  UNION SELECT * FROM (SELECT who AS c FROM invoice WHERE total < 60) AS s) AS abs'
        + ' INTERSECT SELECT * FROM (SELECT who AS c FROM invoice) AS a2');
    assert.deepEqual(multiset(await query.fetch()), multiset(expected));
});

composedTest('a query on a grouped query filters, orders and limits', async (db, rows) => {
    const totals = db.table('app.invoice').query({columns: '$who, SUM($total) AS total', group_by: '$who'});
    const page = totals.query({columns: '@who.name AS name, $total', where: '$total >= :minimum', sqlparams: {minimum: 50},
        order_by: '$total DESC, $who', limit: 2});
    const expected = await rows('SELECT c.name, g.total FROM (SELECT who, SUM(total) AS total FROM invoice GROUP BY who) AS g'
        + ' LEFT JOIN customer c ON c.id = g.who WHERE g.total >= 50 ORDER BY g.total DESC, g.who LIMIT 2');
    assert.deepEqual(values(await page.fetch()), values(expected));
});

composedTest('a relation after a set operation and one more step', async (db, rows) => {
    const query = billed(db).union(buyers(db)).query({columns: '$c, @c.name AS name, @c.@region_id.name AS region', order_by: '$c'});
    // The adapter returns rows as objects: two columns called "name" need distinct aliases.
    const expected = await rows('SELECT u.c, c.name AS name, r.name AS region FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a'
        + ` UNION SELECT * FROM (${LINE_CUSTOMER}) AS b) AS u`
        + ' LEFT JOIN customer c ON c.id = u.c LEFT JOIN region r ON r.id = c.region_id ORDER BY u.c');
    assert.deepEqual(values(await query.fetch()), values(expected));
});

composedTest('an ambiguous position stays readable and refuses navigation', async (db, rows) => {
    const vendors = db.table('app.invoice').query('$vendor AS v');
    const mixed = billed(db).unionAll(vendors);
    const expected = await rows('SELECT * FROM (SELECT who AS c FROM invoice) AS a UNION ALL'
        + ' SELECT * FROM (SELECT vendor AS v FROM invoice) AS b');
    assert.deepEqual(multiset(await mixed.query('$c').fetch()), multiset(expected));
    assert.throws(() => mixed.query('@c.name AS name').compiled, /No unambiguous projected relation/);
    assert.throws(() => billed(db).union(buyers(db)).union(vendors).query('@c.name AS name').compiled, /No unambiguous projected relation/);
});

composedTest('each branch keeps its order, limit and parameters', async (db, rows) => {
    const top = db.table('app.invoice').query({columns: '$who AS c', where: '$total>:t', sqlparams: {t: 40}, order_by: '$total DESC', limit: 2});
    const heavy = db.table('app.line').query({columns: '@invoice_id.who AS b', where: '$qty>:t', sqlparams: {t: 3}, order_by: '$qty DESC', limit: 1});
    const query = top.unionAll(heavy).query({columns: '$c', where: '$c IS NOT NULL'});
    const expected = await rows('SELECT * FROM (SELECT * FROM (SELECT who AS c FROM invoice WHERE total > 40'
        + ' ORDER BY total DESC LIMIT 2) AS a UNION ALL SELECT * FROM (SELECT i.who AS b FROM line l'
        + ' LEFT JOIN invoice i ON i.id = l.invoice_id WHERE l.qty > 3 ORDER BY l.qty DESC LIMIT 1) AS b) AS u'
        + ' WHERE c IS NOT NULL');
    assert.deepEqual(multiset(await query.fetch()), multiset(expected));
    assert.equal(await query.count(), expected.length);
});

composedTest('written names keep their case on every backend', async db => {
    const named = db.table('app.invoice').query({columns: '$who AS Contact', where: '$id=:i', sqlparams: {i: 10}});
    const expected = [{name: 'Contact', dtype: 'I', source: 'app.invoice.who', name_long: null, name_short: null}];
    assert.deepEqual(named.columns, expected);
    assert.deepEqual((await named.fetch()).map(row => row.Contact), [1]);
    assert.deepEqual(values(await named.query('$Contact').fetch()), [[1]]);
    const quoted = db.table('app.invoice').query({columns: '$who AS "Contact"', where: '$id=10'});
    assert.deepEqual(quoted.columns, expected);
    assert.deepEqual(values(await quoted.query('$Contact').fetch()), [[1]]);
});

composedTest('parts lose their order unless a limit needs it', async (db, rows) => {
    const ordered = db.table('app.invoice').query({columns: '$who AS c', order_by: '$total DESC'});
    const top = db.table('app.invoice').query({columns: '$who AS c', order_by: '$total DESC', limit: 2});
    const composed = ordered.unionAll(top).query({columns: '$c', order_by: '$c'});
    assert.equal(composed.compiled.sql.split('ORDER BY').length - 1, 2);  // the limited part and the outer query
    assert.ok(ordered.compiled.sql.includes('ORDER BY'));  // the query alone keeps its order
    const expected = await rows('SELECT c FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a UNION ALL'
        + ' SELECT * FROM (SELECT who AS c FROM invoice ORDER BY total DESC LIMIT 2) AS b) AS u ORDER BY c');
    assert.deepEqual(values(await composed.fetch()), values(expected));
});

composedTest('shared aggregates match scalar subqueries', async (db, rows) => {
    const query = db.table('app.customer').query({columns: '$id, $n_invoices AS n, $invoiced AS total',
        where: '$n_invoices >= :k', sqlparams: {k: 1}, order_by: '$invoiced DESC, $id'});
    const expected = await rows('SELECT c.id, (SELECT count(*) FROM invoice i WHERE i.who = c.id),'
        + ' (SELECT sum(total) FROM invoice i WHERE i.who = c.id) FROM customer c'
        + ' WHERE (SELECT count(*) FROM invoice i WHERE i.who = c.id) >= 1'
        + ' ORDER BY (SELECT sum(total) FROM invoice i WHERE i.who = c.id) DESC, c.id');
    assert.deepEqual(values(await query.fetch()), values(expected));
    assert.equal(query.compiled.sql.includes('LEFT JOIN LATERAL'), false);
});

// The cases of tests/test_composed_reads_backends.py, with SQL, parameters, rows and
// counts of the pinned Python reference (scripts/composed_reads_oracle.py).
const inputs = JSON.parse(readFileSync(new URL('./composed-read-inputs.json', import.meta.url)));
const oracle = JSON.parse(readFileSync(new URL('./fixtures/composed-reads.json', import.meta.url)));
const OPTIONS = ['columns', 'where', 'sqlparams', 'order_by', 'limit', 'group_by'];

function build(db, recipe) {
    if (recipe.operation) return build(db, recipe.left)[recipe.operation](build(db, recipe.right));
    const options = Object.fromEntries(OPTIONS.filter(key => Object.hasOwn(recipe, key)).map(key => [key, recipe[key]]));
    return recipe.source ? build(db, recipe.source).query(options) : db.table(recipe.table).query(options);
}

for (const [index, input] of inputs.entries()) composedTest(`Python corpus: ${input.name}`, async db => {
    const reference = oracle.cases[index];
    assert.equal(reference.name, input.name);
    const query = build(db, input.query);
    if (input.error) {
        assert.throws(() => query.compiled, error => error.message === reference.error);
        return;
    }
    const {expected} = reference;
    assert.equal(query.compiled.sql, expected.sql);
    assert.deepEqual(query.compiled.params, expected.params);
    const rows = await query.fetch();
    if (input.ordered) assert.deepEqual(rows, expected.rows);
    else assert.deepEqual(rows.map(row => JSON.stringify(row)).sort(), expected.rows.map(row => JSON.stringify(row)).sort());
    if (input.count) assert.equal(await query.count(), expected.count);
});
