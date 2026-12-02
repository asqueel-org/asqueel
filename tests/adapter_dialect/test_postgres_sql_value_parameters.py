"""Regression for asqueel#89: a record value reused in a concatenating sql_value.

PostgreSQL gives one type to each server-side parameter. The same parameter
in a varchar column and inside ``||`` got two types and failed with 42P08.
"""
import uuid

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn

pytestmark = pytest.mark.postgresql


def test_varchar_values_reused_in_concatenating_sql_value():
    name = 'sample_codes_' + uuid.uuid4().hex[:12]
    source = SqlDatabaseConfig()
    pkg = source.source.db('sample', implementation='postgres', conninfo=postgres_dsn()).packages().package(
        'demo', sqlschema='pg_temp', sqlprefix=False)
    table = pkg.table(name, pkey='id')
    table.column('id', dtype='I')
    table.column('first_code', size=':4')
    table.column('second_code', size=':4')
    table.column('combined', size=':10', sql_value=':first_code||:second_code')
    db = AsqueelDb(source).session()
    try:
        db.execute(f'CREATE TEMP TABLE "{name}" (id integer PRIMARY KEY, first_code varchar(4), '
                   'second_code varchar(4), combined varchar(10))')
        sample = db.table(f'demo.{name}')
        sample.insert({'id': 1, 'first_code': 'AB', 'second_code': '42'})
        assert [tuple(row) for row in db.execute(f'SELECT combined FROM "{name}"').fetchall()] == [('AB42',)]
        sample.update({'id': 1, 'first_code': 'CD', 'second_code': '99'}, pkey=1)
        assert [tuple(row) for row in db.execute(f'SELECT combined FROM "{name}"').fetchall()] == [('CD99',)]
        db.rollback()
    finally:
        db.shared.close()
