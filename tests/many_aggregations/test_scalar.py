"""One scalar per call, evaluated on the immediate related table."""
import pytest

from asqueel import AsqueelDb, UnsupportedFeatureError
from .conftest import source
from .test_contracts import execute


def test_scalar_values(model, connection):
    q = model.table('app.customer').query(
        '$id, @invoices.count() AS n, @invoices.count($code) AS nc, '
        '@invoices.count(DISTINCT $qty) AS kinds, @invoices.sum(DISTINCT $qty) AS units, '
        '@invoices.sum($total * $qty) AS amount, @invoices.avg($total) AS mean, '
        '@invoices.min($total) AS lo, @invoices.max($total) AS hi, '
        'COALESCE(@large_invoices.sum(COALESCE($total,0)),0) AS large', order_by='$id')
    assert execute(connection, q)[1] == [
        (1, 4, 3, 3, 6, 150, 25, 10, 40, 90),
        (2, 0, 0, 0, None, None, None, None, None, 0),
        (3, 1, 0, 1, 1, 7, 7, 7, 7, 0),
    ]


def test_to_one_then_virtual(model, connection):
    q = model.table('app.invoice').query(
        '$id, @customer_id.@large_invoices.sum($total) AS total',
        where='@customer_id.@invoices.count() > 1', order_by='$id')
    assert execute(connection, q)[1] == [(i, 90) for i in range(1, 5)]


def test_nested_virtual_and_direct(backend, connection):
    config = source(backend)
    invoice = config.source['db.packages.app.tables.invoice']
    invoice.virtualRelation('siblings', table='app.invoice',
                            condition='$vat_id=:var_vat', var_vat='$vat_id')
    invoice.virtualRelation('expensive', relation='@siblings', condition='$total>15')
    invoice.formulaColumn('subtotal', '@expensive.sum($total)', dtype='N')
    db = AsqueelDb(config)
    try:
        # For customer 1 the three large invoices have subtotals 20, 70, 70.
        q = db.table('app.customer').query(
            '$id, @large_invoices.avg(@expensive.sum($total)) AS mean, '
            '@large_invoices.sum($subtotal) AS via_formula, '
            '@large_invoices.sum(@expensive.sum($total * :scale)) AS scaled',
            where='@invoices.exists(@expensive.sum($total) > :minimum)',
            order_by='@large_invoices.max(@expensive.sum($total)) DESC,$id',
            minimum=30, scale=2)
        (row,) = execute(connection, q)[1]
        assert float(row[1]) == pytest.approx(160 / 3)
        assert (row[0], *row[2:]) == (1, 160, 320)
    finally:
        db.closeConnection()


@pytest.mark.parametrize('call', [
    'sum()', 'min()', 'max($id,$qty)', 'avg($qty,)', 'sum($id AS n)', 'count(*)',
    'sum(DISTINCT)', 'count($id,$qty)', 'sum($total,$qty)', 'sum(@lines.aggregate(sum($total)))',
])
def test_invalid_scalar(model, call):
    with pytest.raises((ValueError, UnsupportedFeatureError)):
        model.table('app.customer').query('@invoices.' + call).compiled


def test_nested_measure_reuse(backend, connection):
    config = source(backend)
    line = config.source['db.packages.app'].table('line', pkey='id')
    line.column('id', dtype='L')
    line.column('invoice_id', dtype='L').relation('app.invoice.id', relation_name='lines')
    line.column('amount', dtype='N')
    tax = config.source['db.packages.app'].table('tax', pkey='id')
    tax.column('id', dtype='L')
    tax.column('line_id', dtype='L').relation('app.line.id', relation_name='taxes')
    tax.column('amount', dtype='N')
    db = AsqueelDb(config)
    try:
        cursor = connection.cursor()
        temp = 'TEMP ' if backend == 'postgres' else ''
        cursor.execute(f'CREATE {temp}TABLE app_line (id BIGINT, invoice_id BIGINT, amount NUMERIC)')
        cursor.execute('INSERT INTO app_line VALUES (1,1,10),(2,1,20),(3,2,70),(4,5,5)')
        cursor.execute(f'CREATE {temp}TABLE app_tax (id BIGINT, line_id BIGINT, amount NUMERIC)')
        cursor.execute('INSERT INTO app_tax VALUES (1,1,1),(2,1,2),(3,2,4),(4,3,8)')
        customers = db.table('app.customer')
        nested = '@invoices.sum(@lines.sum(@taxes.sum($amount)))'
        q = customers.query(f'$id,{nested} AS tax', order_by='$id')
        assert execute(connection, q)[1] == [(1, 15), (2, None), (3, None)]
        expr = '@invoices.avg(@lines.sum($amount))'
        q = customers.query(f'$id,{expr} AS total', where=f'{expr}>0', order_by=f'{expr} DESC')
        assert execute(connection, q)[1] == [(1, 50), (3, 5)]
        if backend == 'postgres':
            assert q.sqltext.count('SUM(') == q.sqltext.count('AVG(') == 1
            cursor.execute('EXPLAIN (FORMAT JSON) ' + q.sqltext)
            plan = cursor.fetchone()[0][0]['Plan']

            def line_scans(node):
                return (node.get('Relation Name') == 'app_line') + sum(
                    line_scans(child) for child in node.get('Plans', []))

            assert line_scans(plan) == 1
    finally:
        db.closeConnection()


def test_named_formula_keeps_automatic_measure_name(model, connection):
    q = model.table("app.customer").query("@invoices.sum($double_total)", where="$id=1")
    names, rows = execute(connection, q)
    assert names == ["_at_invoices_double_total_sum"]
    assert list(rows[0]) == [200]
