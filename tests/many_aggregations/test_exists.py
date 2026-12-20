"""Existence predicates use the same child scope and correlation as aggregate()."""
import pytest

from asqueel import AsqueelDb, UnsupportedFeatureError
from .conftest import source
from .test_contracts import execute


@pytest.mark.parametrize('where, expected', [
    ('@invoices.exists()', [1, 3]),
    ('NOT @invoices.exists()', [2]),
    ('@invoices.exists($total > :threshold)', [1]),
    ('@large_invoices.exists()', [1]),
    ('@large_invoices.exists($total=10 OR $total=7)', []),
    ('@above_customer.exists($total=20)', [1]),
    ('@invoices.exists($total>100 OR $total=7)', [3]),
    ('@invoices.exists(COALESCE($code, \'x,y\')=\'x,y\')', [1, 3]),
    ('@invoices.exists(@vat_id.rate=20 AND $adjusted>60)', [1]),
    ('@invoices.exists($id=#THIS.id)', [1]),
    ('@invoices.exists($total>10) AND NOT @invoices.exists($total>50)', [1]),
])
def test_exists_predicates(model, connection, where, expected):
    options = {'threshold': 20} if ':threshold' in where else {}
    q = model.table('app.customer').query('$id', where=where, order_by='$id', **options)
    assert 'EXISTS' in q.sqltext and 'COUNT(' not in q.sqltext.upper()
    assert execute(connection, q)[1] == [(i,) for i in expected]


def test_exists_direct_virtual_and_related_formula(backend, connection):
    config = source(backend)
    customer = config.source['db.packages.app.tables.customer']
    customer.virtualRelation('direct', table='app.invoice',
                             condition='$customer_id=:var_owner', var_owner='$id')
    customer.formulaColumn('has_large', '@direct.exists($total>:minimum)', var_minimum=35, dtype='B')
    db = AsqueelDb(config)
    try:
        q = db.table('app.invoice').query(
            '$id', where='@customer_id.has_large AND $total<:minimum', minimum=25, order_by='$id')
        assert execute(connection, q)[1] == [(1,), (2,)]
        q = db.table('app.invoice').query(
            '$id', where='@customer_id.@direct.exists($total>35)', order_by='$id')
        assert execute(connection, q)[1] == [(1,), (2,), (3,), (4,)]
    finally:
        db.closeConnection()


def test_exists_invalid_arguments(model):
    table = model.table('app.customer')
    with pytest.raises(ValueError, match='at most one condition'):
        table.query('$id', where='@invoices.exists($total>10,$qty>1)').compiled
    with pytest.raises(ValueError, match='missing closing parenthesis'):
        table.query('$id', where='@invoices.exists($total>10').compiled
    with pytest.raises(UnsupportedFeatureError, match='towards many'):
        model.table('app.invoice').query('$id', where='@customer_id.exists()').compiled
