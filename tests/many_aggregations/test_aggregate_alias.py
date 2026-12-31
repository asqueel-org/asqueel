"""Only the full projection name is accepted."""
import pytest

from asqueel import UnsupportedFeatureError

from .test_contracts import execute


@pytest.mark.parametrize('expression', [
    '@invoices.aggregate(count() AS n, sum($total) AS amount)',
    '@invoices.aggregate(sum($total), avg($qty))',
    '@large_invoices.aggregate(sum($total + :delta) AS adjusted)',
    "@invoices.aggregate(order_by='$id DESC', sum(COALESCE(NULLIF($code, ''), '-'), ',') AS codes)",
    '@invoices.aggregate(count() AS n, pivot=($qty, [1:4]))',
])
def test_projection_spelling(model, connection, expression):
    table = model.table('app.customer')
    bindings = {'delta': 2} if ':delta' in expression else {}
    new = table.query('$id,' + expression, order_by='$id', **bindings)
    old = table.query('$id,' + expression.replace('.aggregate(', '.aggr('), order_by='$id', **bindings)
    assert execute(connection, new)
    with pytest.raises(UnsupportedFeatureError):
        _ = old.compiled


def test_reject_mixed_spelling(model):
    with pytest.raises(UnsupportedFeatureError):
        model.table('app.customer').query(
            '$id, @invoices.aggregate(count() AS n), @invoices.aggr(sum($total) AS amount)'
        ).compiled


@pytest.mark.parametrize('name', ['aggregate', 'aggr'])
@pytest.mark.parametrize('columns, options', [
    ('COALESCE(@invoices.{name}(sum($total)),0)', {}),
    ('@invoices.{name}(count()) AS n', {}),
    ('$id', {'where': '@invoices.{name}(count())>0'}),
    ('$id', {'order_by': '@invoices.{name}(sum($total)) DESC'}),
    ("@invoices.{name}(count($id), order_by=$id)", {}),
    ('@invoices.{name}(count(),pivot=($qty,[1:1]))', {}),
])
def test_projection_restrictions(model, name, columns, options):
    with pytest.raises((UnsupportedFeatureError, ValueError)):
        model.table('app.customer').query(
            columns.format(name=name), **{k: v.format(name=name) for k, v in options.items()}
        ).compiled


@pytest.mark.parametrize('options', ['', ', order_by=$id'])
def test_partial_name_is_not_an_alias(model, options):
    with pytest.raises(UnsupportedFeatureError):
        model.table('app.customer').query(f'@invoices.aggregat(count(){options})').compiled


@pytest.mark.parametrize('engine', ['python', 'rust_raw'])
def test_escaped_inner_alias(backend, connection, engine):
    from asqueel import AsqueelDb
    from .conftest import source

    owner = AsqueelDb(source(backend), read_compiler=engine)
    try:
        table = owner.table('app.customer')
        query = table.query('@invoices.aggregate(sum($total) AS "€ ""$id"" AS x, n")',
                            order_by='$id')
        names, rows = execute(connection, query)
        assert names == [column['name'] for column in query.columns] == ['€ "$id" AS x, n']
        assert rows == execute(connection, table.query('@invoices.sum($total)', order_by='$id'))[1]
    finally:
        owner.close()
