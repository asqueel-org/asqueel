"""Whole-query results through the public PostgreSQL table/query/fetch API."""
from collections import Counter
from operator import add, and_, or_, sub

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn

pytestmark = pytest.mark.postgresql


@pytest.fixture(scope='module')
def sales():
    config = SqlDatabaseConfig()
    root = config.source.db('composed_reads', implementation='postgres')
    root.connection('main', dsn=postgres_dsn())
    package = root.packages().package('app', sqlschema='pg_temp', sqlprefix=False)
    customers = package.table('customer', pkey='id')
    customers.column('id', dtype='I')
    customers.column('name', dtype='T')
    sale = package.table('sale', pkey='id')
    sale.column('id', dtype='I')
    sale.column('customer_id', dtype='I').relation('app.customer.id')
    sale.column('label', dtype='T')
    sale.column('amount', dtype='I')
    owner = AsqueelDb(config)
    db = owner.open()
    try:
        db.execute('CREATE TEMP TABLE customer(id integer PRIMARY KEY, name text)').close()
        db.execute('CREATE TEMP TABLE sale(id integer PRIMARY KEY, customer_id integer, label text, amount integer)').close()
        db.execute("INSERT INTO customer VALUES (1, 'North'), (2, 'South')").close()
        db.execute("""INSERT INTO sale VALUES
            (1,1,'Ada',100), (2,2,'Ada',120), (3,1,NULL,50),
            (4,2,NULL,75), (5,NULL,'Bo',10), (6,1,'Bo',NULL)""").close()
        db.commit()
        yield db.table('app.sale')
    finally:
        db.rollback()
        owner.close()


@pytest.mark.parametrize(('operator', 'expected'), [
    (add, ['Ada', 'Ada']), (or_, ['Ada', 'Ada']), (and_, []), (sub, ['Ada']),
])
def test_outer_projection_preserves_whole_row_set_semantics(sales, operator, expected):
    left = sales.query('$id,$label', where='$id=:n', n=1)
    right = sales.query('$id,$label', where='$id=:n', n=2)
    rows = operator(left, right).query('$label').fetch()
    assert [row['label'] for row in rows] == expected


@pytest.mark.parametrize(('operator', 'expected'), [
    (add, {'Ada': 1, None: 1}), (or_, {'Ada': 3, None: 3}),
    (and_, {'Ada': 1, None: 1}), (sub, {}),
])
def test_set_operators_compare_nulls_and_preserve_left_names(sales, operator, expected):
    left = sales.query('$label AS left_label', where='$id<=:bound', bound=3)
    right = sales.query('$label AS right_label', where='$id BETWEEN 2 AND :bound', bound=4)
    rows = operator(left, right).fetch()
    assert Counter(row['left_label'] for row in rows) == expected


def test_intersection_respects_explicit_grouping(sales):
    first = sales.query('$id', where='$id<=2')
    second = sales.query('$id', where='$id BETWEEN 2 AND 3')
    third = sales.query('$id', where='$id=2')
    assert [row['id'] for row in ((first + second) & third).fetch()] == [2]
    assert sorted(row['id'] for row in (first + (second & third)).fetch()) == [1, 2]


def test_compiled_leaf_can_be_reused_with_local_limit_and_bindings(sales):
    left = sales.query('$id', where='$id>=:cut', cut=2, order_by='$id DESC', limit=2, offset=1)
    right = sales.query('$id', where='$id<=:cut', cut=2, order_by='$id DESC', limit=1)
    compiled = left.compiled
    union = left | right
    filtered = union.query('$id', where='$id>:cut', cut=3, order_by='$id')
    assert [row['id'] for row in filtered.fetch()] == [4, 5]
    assert sorted(row['id'] for row in union.fetch()) == [2, 4, 5]
    assert left.compiled is compiled
    assert [row['id'] for row in left.fetch()] == [5, 4]


def test_grouped_foreign_key_survives_two_derived_levels(sales):
    totals = sales.query('$customer_id,SUM($amount) AS total', group_by='$customer_id')
    visible = totals.query('$customer_id,$total', where='$total>:cut', cut=140)
    names = visible.query('@customer_id.name AS region,$total', where='$total<:cut',
                          cut=190, order_by='@customer_id.name')
    assert [(row['region'], row['total']) for row in names.fetch()] == [('North', 150)]
    wide = totals.query('@customer_id.name AS region,$total')
    assert Counter((row['region'], row['total']) for row in wide.fetch()) == {
        ('North', 150): 1, ('South', 195): 1, (None, 10): 1,
    }


def test_literal_aliases_and_real_references_in_same_projection(sales):
    columns = ('$id AS "@customer_id.name", @customer_id.name AS "$id", '
               '$amount + :delta AS "total  as  $$ #ENV(test)", $label AS "__asql_alias_0"')
    query = sales.query(columns, where='$id=:n', n=1, delta=7)
    names = ['@customer_id.name', '$id', 'total  as  $$ #ENV(test)', '__asql_alias_0']
    assert [field['name'] for field in query.columns] == names
    row, = query.fetch()
    assert list(row.keys()) == names
    assert list(row) == [1, 'North', 107, 'Ada']
