"""Public Python query and write paths against the optional embedded driver."""
from decimal import Decimal

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig, UnsupportedFeatureError
from asqueel.errors import MigrationError

duckdb = pytest.importorskip('duckdb')


def application(filename, key_dtype='serial', **relation_options):
    class Recipe(SqlDatabaseConfig):
        def main(self, root):
            database = root.db('sales', implementation='duckdb')
            database.connection(name=str(filename), implementation='duckdb')
            pkg = database.packages().package('sales', sqlschema='main', sqlprefix=False)
            customer = pkg.table('customer', pkey='id')
            customer.column('id', dtype='L')
            customer.column('name')
            item = pkg.table('item', pkey='id')
            item.column('id', dtype=key_dtype)
            item.column('customer_id', dtype='L').relation('sales.customer.id', relation_name='items',
                                                          **relation_options)
            item.column('amount', dtype='N')

    return AsqueelDb(Recipe)


@pytest.fixture(params=['file', 'memory'])
def db(request, tmp_path):
    filename = tmp_path / 'sales.duckdb' if request.param == 'file' else ':memory:'
    shared = application(filename)
    session = shared.open()
    try:
        session.execute('CREATE SEQUENCE item_seq').close()
        session.execute('CREATE TABLE customer (id BIGINT PRIMARY KEY, name VARCHAR)').close()
        session.execute("CREATE TABLE item (id BIGINT PRIMARY KEY DEFAULT nextval('item_seq'), "
                        "customer_id BIGINT, amount DECIMAL(8,2))").close()
        session.commit()
        yield session
    finally:
        shared.close()


def test_crud_relations_and_rollback(db):
    customers, items = db.table('sales.customer'), db.table('sales.item')
    customers.insert({'id': 1, 'name': 'Ada'})
    customers.sql_insert([{'id': 2, 'name': 'Alan'}, {'id': 3, 'name': 'Grace'}])
    item = items.sql_insert({'customer_id': 1, 'amount': Decimal('14.50')})
    assert item['id'] == 1
    db.commit()
    rows = items.query('$amount,@customer_id.name AS who', where='$customer_id IN :ids',
                       ids=[1, 2]).fetch()
    assert [dict(row) for row in rows] == [{'who': 'Ada', 'amount': Decimal('14.50')}]
    assert [row['n'] for row in customers.query('@items.aggregate(count() AS n)', order_by='$id').fetch()] == [1, 0, 0]
    customers.update({'id': 1, 'name': 'Augusta'}, old_record={'id': 1, 'name': 'Ada'})
    assert customers.query('$name', where='$id=1').fetchRecord()['name'] == 'Augusta'
    assert customers.query(where='$id=3').sql_update({'name': 'Hopper'}) == 1
    assert customers.query(where='$id=2').sql_delete() == 1
    db.rollback()
    assert [r['name'] for r in customers.query('$name', order_by='$id').fetch()] == ['Ada', 'Alan', 'Grace']


def test_empty_list_nulls_and_case_sensitive_bindings(db):
    row = db.execute("SELECT :A AS upper, :a AS lower, ':not_a_bind' AS literal, "
                     "1 IN :ids AS empty, 3 NOT IN :values AS unknown /* :ignored */",
                     {'A': 5, 'a': 9, 'ids': [], 'values': (1, None), 'extra': 12}).fetchone()
    assert dict(row) == {'upper': 5, 'lower': 9, 'literal': ':not_a_bind', 'empty': False, 'unknown': None}
    query = db.table('sales.customer').query('$id', where='$id = :env_owner')
    db.table('sales.customer').sql_insert([{'id': 1}, {'id': 2}])
    for owner in (1, 2):
        with db.tempEnv(owner=owner):
            assert query.fetchPkeys() == [owner]


def test_overlapping_cursors_and_counts(db):
    first = db.execute('SELECT range AS n FROM range(5) ORDER BY n')
    assert first.fetchone()['n'] == 0
    written = db.execute("INSERT INTO customer VALUES (7, 'città') RETURNING id AS \"Count\"")
    assert written.fetchone()['Count'] == 7
    assert [r['n'] for r in first.fetchmany(2)] == [1, 2]
    assert [r['n'] for r in first.fetchall()] == [3, 4]
    first.close()
    result = db.execute("UPDATE customer SET name = 'returning' WHERE id=7")
    assert result.rowcount == 1 and result.description is None
    assert db.execute('SELECT 9 AS "Count"').fetchone()['Count'] == 9


def test_error_rolls_back_and_session_reopens(db):
    db.table('sales.customer').sql_insert({'id': 1})
    with pytest.raises(duckdb.ConstraintException):
        db.table('sales.customer').sql_insert({'id': 1})
    assert db.table('sales.customer').query().count() == 0
    db.table('sales.customer').sql_insert({'id': 2})
    db.commit()
    shared = db.shared
    db.close()
    assert shared.open().table('sales.customer').query().fetchPkeys() == [2]


def test_unavailable_capabilities_are_explicit(db):
    with pytest.raises(UnsupportedFeatureError, match='for_update'):
        db.table('sales.customer').query('$id', for_update=True).compiled
    with pytest.raises(UnsupportedFeatureError, match='table locks'):
        db.table('sales.customer').lock()
    with pytest.raises(UnsupportedFeatureError, match='deferred constraints'):
        db.setConstraintsDeferred()


def test_memory_database_is_not_migrated():
    shared = application(':memory:')
    try:
        with pytest.raises(MigrationError, match='not :memory:'):
            shared.open().migration_plan()
    finally:
        shared.close()


def test_migrate_creates_then_extends_a_file(tmp_path):
    adapters = pytest.importorskip('asqueel_migration.adapters')
    if 'duckdb' not in adapters.DATABASE_CLASSES:
        pytest.skip('the installed asqueel-migration has no DuckDB backend')
    filename = tmp_path / 'fresh.duckdb'
    shared = application(filename)
    try:
        db = shared.open()
        db.migrate()
        db.table('sales.customer').insert({'id': 1, 'name': 'Ada'})
        db.table('sales.item').insert({'id': 10, 'customer_id': 1, 'amount': Decimal('2.50')})
        db.commit()
        assert db.migration_plan()['sql'].strip() == ''
        db.close()
    finally:
        shared.close()
    with duckdb.connect(str(filename)) as check:
        assert check.execute('SELECT name FROM customer').fetchall() == [('Ada',)]
        # The relation is a foreign key without an action: DuckDB refuses an unknown customer.
        assert check.execute("SELECT count(*) FROM duckdb_constraints() "
                             "WHERE constraint_type = 'FOREIGN KEY'").fetchone() == (1,)
        with pytest.raises(duckdb.ConstraintException):
            check.execute('INSERT INTO item VALUES (11, 2, 1.00)')


def test_relations_take_the_adapter_default(tmp_path):
    shared = application(tmp_path / 'sales.duckdb')
    try:
        relation = shared.config.builder.render(mode='migration')['root']['schemas']['main'][
            'tables']['item']['relations']
        assert [item['attributes'].get('on_update') for item in relation.values()] == [None]
        joiner = shared.model.table('sales.item').relations.get_node('@customer_id').attr['joiner']
        assert joiner.get('onUpdate_sql') is None
    finally:
        shared.close()


def test_explicit_cascade_is_refused(tmp_path):
    adapters = pytest.importorskip('asqueel_migration.adapters')
    if 'duckdb' not in adapters.DATABASE_CLASSES:
        pytest.skip('the installed asqueel-migration has no DuckDB backend')
    shared = application(tmp_path / 'sales.duckdb', onUpdate_sql='cascade')
    try:
        with pytest.raises(MigrationError):
            shared.open().migrate()
    finally:
        shared.close()


def test_ordered_collections(db):
    import json
    db.table('sales.customer').sql_insert([{'id': 1}, {'id': 2}])
    db.table('sales.item').sql_insert([{'id': 1, 'amount': 23, 'customer_id': 1},
                                      {'id': 2, 'amount': 29, 'customer_id': 1}])
    rows = db.table('sales.customer').query(
        "@items.order_by('$amount DESC').aggregate(join($id, ',') AS ids, to_json($id) AS entries)",
        order_by='$id').fetch()
    assert rows[0]['ids'] == '2,1' and json.loads(rows[0]['entries']) == [{'id': 2}, {'id': 1}]
    assert rows[1]['ids'] == '' and json.loads(rows[1]['entries']) == []


def test_compiled_query_runs_directly_on_duckdb():
    adapter = application(':memory:').adapter
    query = adapter.prepare_sql('SELECT :id AS first, :ID AS second', {'id': 2, 'ID': 3}, {})
    with duckdb.connect(':memory:') as native:
        assert native.execute(query.sql, dict(query.params)).fetchone() == (2, 3)


def test_fetch_row_factory_without_driver_hook(db):
    customers = db.table('sales.customer')
    customers.sql_insert([{'id': 1, 'name': 'Ada'}, {'id': 2, 'name': None}])
    query = customers.query('$name AS label, $id', order_by='$id')
    assert query.fetch(row_factory=tuple) == [('Ada', 1), (None, 2)]
    assert query.fetch(row_factory=dict) == [{'label': 'Ada', 'id': 1}, {'label': None, 'id': 2}]
    assert query.fetch(row_factory=lambda label, id: label or str(id)) == ['Ada', '2']
    assert query.fetch()[0]['label'] == 'Ada'
