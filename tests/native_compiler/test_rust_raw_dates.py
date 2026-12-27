"""The Rust bridge must accept real date objects, including in composed reads."""
import os
from datetime import date, datetime

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.rust_raw import _json_default


def test_calendar_date_without_implicit_datetime_truncation():
    assert _json_default(date(2024, 2, 29)) == '2024-02-29'
    with pytest.raises(TypeError, match='datetime'):
        _json_default(datetime(2024, 2, 29, 15, 30))


@pytest.mark.skipif(not os.environ.get('ASQUEEL_RAW_LIBRARY'), reason='requires Rust read library')
def test_rust_dates_in_composed_query():
    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation='sqlite')
    source.connection('main', database=':memory:')
    pkg = source.packages().package('app', sqlprefix=False, sqlschema='main')
    table = pkg.table('invoice', pkey='id')
    table.column('id', dtype='L')
    table.column('issued', dtype='D')
    owner = AsqueelDb(cfg, read_compiler='rust_raw')
    try:
        with owner.open() as db:
            db.execute('CREATE TABLE invoice(id INTEGER PRIMARY KEY, issued DATE)').close()
            db.execute("INSERT INTO invoice VALUES (1,'2024-02-29'),(2,'2025-01-01')").close()
            invoices = db.table('app.invoice')
            first = invoices.query('$id', where='$issued >= :start', start=date(2024, 2, 29))
            second = invoices.query('$id', where='$issued >= :start', start=date(2025, 1, 1))
            assert second.fetch(row_factory=tuple) == [(2,)]
            both = first.unionAll(second).query('$id', order_by='$id')
            assert dict(both.compiled.params) == {
                'read1_start': date(2024, 2, 29),
                'read2_start': date(2025, 1, 1),
            }
            assert both.fetch(row_factory=tuple) == [(1,), (2,), (2,)]
            db.abort()
    finally:
        owner.close()


@pytest.mark.skipif(not os.environ.get('ASQUEEL_RAW_LIBRARY'), reason='requires Rust read library')
@pytest.mark.parametrize('options', [{}, {'read_compiler': 'rust'}])
def test_sqlite_uses_native_compiler_without_postgres_rewrites(options):
    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation='sqlite')
    source.connection('main', database=':memory:')
    pkg = source.packages().package('app', sqlprefix=False, sqlschema='main')
    pkg.table('invoice', pkey='id').column('id', dtype='L')
    owner = AsqueelDb(cfg, **options)
    try:
        with owner.open() as db:
            assert db.compiler.optimize is False
            assert db.table('app.invoice').query('$id').compiled
            assert db.compiler.native_calls == 1
    finally:
        owner.close()


@pytest.mark.skipif(not os.environ.get('ASQUEEL_BUILD_LIBRARY'), reason='requires optimizer ABI')
def test_optimized_compiler_preserves_parameters(monkeypatch):
    monkeypatch.setenv('ASQUEEL_RAW_LIBRARY', os.environ['ASQUEEL_BUILD_LIBRARY'])
    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation='postgres')
    source.connection('main', database='unused', implementation='postgres')
    pkg = source.packages().package('app')
    pkg.table('customer', pkey='id').column('id', dtype='L')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', dtype='L')
    invoice.column('total', dtype='L')
    invoice.column('customer_id', dtype='L').relation('app.customer.id', relation_name='invoices')
    owner = AsqueelDb(cfg)
    try:
        with owner.open() as db:
            plan = db.compiler.plan_select('app.invoice', columns='$id', where='$id=:n', sqlparams={'n': 7})
            assert plan.optimization == 'unchanged'
            assert plan.params['n'] == 7
            assert db.compiler.native_calls == 1
            grouped = db.compiler.plan_select(
                'app.customer',
                columns='$id, @invoices.count() AS n, @invoices.sum($total) AS amount',
                order_by='$id',
            )
            assert grouped.optimization == 'grouped_measures'
            assert 'GROUP BY' in grouped.get_sqltext(db.adapter)
            assert db.compiler.native_calls == 2
    finally:
        owner.close()


def test_missing_library_does_not_switch_compilers(monkeypatch, tmp_path):
    monkeypatch.setenv('ASQUEEL_RAW_LIBRARY', str(tmp_path / 'not-installed'))
    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation='sqlite')
    source.connection('main', database=':memory:')
    pkg = source.packages().package('app', sqlprefix=False, sqlschema='main')
    pkg.table('invoice', pkey='id').column('id', dtype='L')
    for options in ({}, {'read_compiler': 'python'}):
        owner = AsqueelDb(cfg, **options)
        try:
            with owner.open() as db:
                if options:
                    assert db.table('app.invoice').query('$id').compiled
                else:
                    with pytest.raises(RuntimeError, match='ASQUEEL_RAW_LIBRARY'):
                        db.table('app.invoice').query('$id').compiled
        finally:
            owner.close()


@pytest.mark.skipif(not os.environ.get('ASQUEEL_RAW_LIBRARY'), reason='requires Rust read library')
def test_default_preserves_plan_inputs_and_error_types():
    from decimal import Decimal
    from asqueel import UnsupportedFeatureError

    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation='sqlite')
    source.connection('main', database=':memory:')
    pkg = source.packages().package('app', sqlprefix=False, sqlschema='main')
    pkg.table('customer', pkey='id').column('id', dtype='L')
    table = pkg.table('invoice', pkey='id')
    table.column('id', dtype='L')
    table.column('customer_id', dtype='L').relation('app.customer.id', relation_name='invoices')
    owner = AsqueelDb(cfg)
    try:
        with owner.open() as db:
            plan = db.compiler.plan_select('app.invoice', '$id', where='$id>:bound',
                                           sqlparams={'bound': Decimal('2.25')})
            assert isinstance(plan.params['bound'], Decimal)
            assert plan.columns and ':bound' in plan.where
            assert db.compiler.native_calls == 1
            with pytest.raises(UnsupportedFeatureError, match='towards many'):
                db.table('app.invoice').query('$id', where='@customer_id.exists()').compiled
    finally:
        owner.close()
