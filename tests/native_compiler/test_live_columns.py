"""Regression cases for mutable declarations and typed parameters on native reads."""
import os
from copy import deepcopy
from datetime import time, timedelta, timezone

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig

pytestmark = pytest.mark.skipif(not os.environ.get('ASQUEEL_RAW_LIBRARY'), reason='requires Rust read library')


def recipe(dialect, schema='public'):
    cfg = SqlDatabaseConfig()
    source = cfg.source.db('sales', implementation=dialect)
    if dialect == 'sqlite':
        source.connection('main', database=':memory:')
    pkg = source.packages().package('app', sqlprefix=False, sqlschema='main' if dialect == 'sqlite' else schema)
    table = pkg.table('invoice', pkey='id')
    table.column('id', dtype='L')
    table.formulaColumn('scaled', '$id*:factor', var_factor=5, dtype='N')
    table.formulaColumn('total', dtype='L', select=dict(
        table='app.invoice', columns='SUM($id)', where='$id=:k', sqlparams={'k': 1}))
    return cfg


@pytest.mark.parametrize('engine', ['rust_raw', 'rust'])
def test_new_reads_observe_edits_without_mutating_previous_plans_or_recipe(engine):
    cfg = recipe('sqlite')
    before = cfg.source.to_tytx()
    owner = AsqueelDb(cfg, read_compiler=engine)
    try:
        with owner.open() as db:
            db.execute('CREATE TABLE invoice(id INTEGER PRIMARY KEY)').close()
            db.execute('INSERT INTO invoice VALUES (1), (2)').close()
            table = db.table('app.invoice')
            columns = table.model.virtual_columns
            original = table.query('$scaled', order_by='$id')
            assert original.fetch(row_factory=tuple) == [(5,), (10,)]
            release = db.compiler._release
            assert table.query('$total', limit=1).fetch(row_factory=tuple) == [(1,)]
            assert db.compiler._release is release
            columns['scaled'].attributes['var_factor'] = 31
            columns['total'].attributes['select']['sqlparams']['k'] = 2
            assert table.query('$scaled,$total', order_by='$id').fetch(row_factory=tuple) == [(31, 2), (62, 2)]
            assert not release.alive
            assert original.fetch(row_factory=tuple) == [(5,), (10,)]
            current = db.compiler._release
            copied = deepcopy(columns['total'].attributes)
            copied['select']['sqlparams']['k'] = 10
            assert table.query('$total', limit=1).fetch(row_factory=tuple) == [(2,)]
            assert db.compiler._release is current
            columns['scaled'].attributes.update(sql_formula='$id+:factor', var_factor=4)
            assert table.query('$scaled', order_by='$id').fetch(row_factory=tuple) == [(5,), (6,)]
            db.abort()
    finally:
        owner.close()
    assert cfg.source.to_tytx() == before


def test_edits_before_first_use_and_between_sessions():
    owner = AsqueelDb(recipe('postgres'))
    try:
        with owner.open() as a, owner.open() as b:
            column = owner.model.table('app.invoice').virtual_columns['scaled']
            column.attributes['var_factor'] = 12

            def factor(db):
                return list(db.table('app.invoice').query('$scaled').compiled.params.values())

            assert factor(a) == [12]
            assert factor(b) == [12]
            column.attributes['var_factor'] = 14
            assert factor(a) == [14]
            assert factor(b) == [14]
            column.attributes['var_factor'] = 5
            assert factor(a) == [5]
    finally:
        owner.close()


@pytest.mark.parametrize('engine', ['rust_raw', 'rust'])
def test_clock_parameters_preserve_type_precision_and_independent_scopes(engine):
    owner = AsqueelDb(recipe('postgres'), read_compiler=engine)
    try:
        table = owner.table('app.invoice')
        early = time(0, 0, 0, 5)
        late = time(23, 59, 59, 123456, tzinfo=timezone(timedelta(hours=5, minutes=30)), fold=1)
        first = table.query('$id', where=':clock IS NOT NULL', clock=early)
        second = table.query('$id', where=':clock IS NOT NULL', clock=late)
        assert first.compiled.params['clock'] == early
        assert second.compiled.params['clock'].fold == 1
        params = first.unionAll(second).compiled.params
        assert params == {'read1_clock': early, 'read2_clock': late}
        assert params['read2_clock'].fold == 1
    finally:
        owner.close()


@pytest.mark.postgresql
def test_clock_bound_by_psycopg():
    from tests.native_support import postgres_dsn
    import psycopg

    owner = AsqueelDb(recipe('postgres', schema='pg_temp'))
    try:
        clock = time(7, 8, 9, 123456)
        zoned = time(0, 0, 1, 123, tzinfo=timezone(timedelta(hours=-3)))
        compiled = owner.table('app.invoice').query(
            'CAST(:clock AS TIME) AS t, CAST(:zoned AS TIMETZ) AS z',
            clock=clock, zoned=zoned).compiled
        with psycopg.connect(postgres_dsn()) as connection:
            connection.execute('CREATE TEMP TABLE invoice (id bigint)')
            connection.execute('INSERT INTO invoice VALUES (1)')
            assert connection.execute(compiled.sql, compiled.params).fetchone() == (clock, zoned)
    finally:
        owner.close()
