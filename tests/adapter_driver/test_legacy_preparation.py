"""Legacy execute/adapter preparation contracts, with all database I/O denied."""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path

import pytest

from asqueel.adapters.postgres import SqlDbAdapter as PostgresAdapter
from asqueel.adapters.sqlite import SqlDbAdapter as SqliteAdapter


ORACLE = json.loads((Path(__file__).parents[1] / 'oracles/legacy_r3.json').read_text())


def decode(value):
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, dict):
        if set(value) == {'type', 'value'}:
            kind, data = value['type'], value['value']
            if kind in ('tuple', 'set'):
                return {'tuple': tuple, 'set': set}[kind](decode(data))
            return {'bytes': bytes.fromhex, 'date': date.fromisoformat,
                    'datetime': datetime.fromisoformat, 'Decimal': Decimal}[kind](data)
        return {key: decode(item) for key, item in value.items()}
    return value


@pytest.fixture(autouse=True)
def no_io(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail('SQL preparation attempted database I/O or a second structured formatting pass')
    for driver in (PostgresAdapter, SqliteAdapter):
        monkeypatch.setattr(driver, 'connect', denied)
        monkeypatch.setattr(driver, 'execute', denied)
        assert not hasattr(driver, 'prepare')


@pytest.mark.parametrize('record', ORACLE['records'], ids=lambda r: ':'.join(
    [r['kind'], r.get('dialect', 'postgres'), r['name']]))
def test_original_preparation_oracle(record):
    params = decode(record['params'])
    before = deepcopy(params)
    if record['kind'] == 'pg3_collection':
        values = deepcopy(params)
        actual = {'sql': PostgresAdapter(None).adaptTupleListSet(record['sql'], values), 'params': values}
    else:
        driver = PostgresAdapter(None) if record['dialect'] == 'postgres' else SqliteAdapter(None)
        query = driver.prepare_sql(record['sql'], params, decode(record['snapshot']))
        actual = {'sql': query.sql, 'params': dict(query.params)}
    expected = decode(record['legacy']['value'])
    if record['kind'] == 'prepared' and record['name'] == 'missing':
        # Keep the fa35e5ad oracle intact; develop 5ddb6813dc changes this case.
        expected['params']['missing'] = None
    if (record['kind'], record.get('dialect'), record['name']) == ('prepared', 'sqlite', 'literal_operator'):
        # Approved ILIKE fix: literals stay intact; retain the historical oracle.
        expected['sql'] = record['sql']
    if (record['kind'], record.get('dialect'), record['name']) == ('prepared', 'postgres', 'literal_binding'):
        # Issue #35 deliberately differs from the historical interpolation bug.
        expected['sql'] = record['sql']
    if (record['kind'], record.get('dialect'), record['name']) in (
            ('prepared', 'postgres', 'percent'), ('prepared', 'postgres', 'percent_bound')):
        # asqueel#19 doubles every % outside a binding, the legacy %% of the input included.
        expected['sql'] = expected['sql'].replace('%%', '%%%%')
    if 'ids' in params and (' IN :ids' in record['sql'] or record.get('dialect') == 'sqlite'):
        # These cases deliberately replace legacy expansion and its collisions.
        values = list(params['ids'])
        if record.get('dialect') == 'sqlite':
            members = {f'__asq_l1_{i}': v for i, v in enumerate(values)}
            tokens = ','.join(':' + k for k in members) or 'SELECT NULL WHERE 1=0'
            sql = record['sql'].replace(':ids ', f'({tokens}) ')
            expected = {'sql': sql, 'params': {**members, **{k: v for k, v in params.items() if k != 'ids'}}}
        else:
            sql = record['sql'].replace('NOT IN :ids', '<> ALL(:ids)').replace('IN :ids', '= ANY(:ids)')
            if record['kind'] == 'prepared':
                for key in sorted(params, key=len, reverse=True):
                    sql = sql.replace(':' + key, '%(' + key + ')s')
            expected = {'sql': sql, 'params': dict(params, ids=values)}
    assert actual == expected
    assert params == before


@pytest.mark.parametrize('driver', [PostgresAdapter(None), SqliteAdapter(None)], ids=['postgres', 'sqlite'])
def test_common_value_preparation_does_not_modify_inputs(driver):
    args = {'value': b'\\$id', 'escaped': r'\@customer_id.name', 'day': date(2026, 10, 14),
            'amount': Decimal('12.50'), 'absent': None}
    original = deepcopy(args)
    query = driver.prepare_sql('SELECT :value,:escaped,:day,:amount,:absent', args, {})
    assert query.params == dict(original, value='$id', escaped='@customer_id.name')
    assert args == original


@pytest.mark.parametrize('driver', [PostgresAdapter(None), SqliteAdapter(None)], ids=['postgres', 'sqlite'])
def test_environment_defaults_explicit_override_and_snapshot(driver):
    snapshot = {'workdate': date(2026, 10, 14)}
    query = driver.prepare_sql('SELECT :env_workdate,:env_missing', {}, snapshot)
    assert query.params == {'env_workdate': snapshot['workdate'], 'env_missing': None}
    assert query.environment_keys == ('missing', 'workdate')
    explicit = driver.prepare_sql('SELECT :env_workdate', {'env_workdate': None}, snapshot)
    assert explicit.params == {'env_workdate': None}
    assert explicit.environment_keys == ()


@pytest.mark.parametrize('driver', [PostgresAdapter(None), SqliteAdapter(None)], ids=['postgres', 'sqlite'])
@pytest.mark.parametrize('params', [None, {}, {'root_fkey': None}])
def test_missing_binding_is_prepared_as_null(driver, params):
    # GenroPy 5ddb6813dc: missing and explicit None have the same value.
    before = deepcopy(params)
    query = driver.prepare_sql('SELECT :root_fkey IS NULL AS missing', params, {})
    placeholder = '%(root_fkey)s' if driver.dialect == 'postgres' else ':root_fkey'
    assert query.sql == f'SELECT {placeholder} IS NULL AS missing'
    assert query.params == {'root_fkey': None}
    assert query.input_parameters == ('root_fkey',)
    assert params == before


@pytest.mark.parametrize('driver', [PostgresAdapter(None), SqliteAdapter(None)], ids=['postgres', 'sqlite'])
@pytest.mark.parametrize('value', [0, False, '', 'ROOT'])
def test_missing_binding_preserves_explicit_values_and_environment(driver, value):
    params = {'root_fkey': value, 'unused': 9}
    before = deepcopy(params)
    snapshot = {'binding_probe': 'environment'}
    query = driver.prepare_sql(
        'SELECT :root_fkey AS supplied, :missing IS NULL AS missing, '
        ':env_binding_probe AS context', params, snapshot)
    assert query.params == dict(params, missing=None, env_binding_probe='environment')
    assert params == before
    assert snapshot == {'binding_probe': 'environment'}


@pytest.mark.parametrize('driver', [PostgresAdapter(None), SqliteAdapter(None)], ids=['postgres', 'sqlite'])
def test_missing_bindings_respect_escapes_collections_and_environment_override(driver):
    params = {'ids': [1, 2], 'env_binding_probe': None}
    query = driver.prepare_sql(
        r"SELECT '\:literal', CAST(:missing AS INTEGER), :env_binding_probe WHERE 1 IN :ids",
        params, {'binding_probe': 'environment'})
    ids = {'ids': [1, 2]} if driver.dialect == 'postgres' else {'__asq_l1_0': 1, '__asq_l1_1': 2}
    assert query.params == {'missing': None, 'env_binding_probe': None, **ids}
    assert query.environment_keys == ()
    assert params == {'ids': [1, 2], 'env_binding_probe': None}


def test_original_base_adapter_sqltext_shapes():
    # Port of TestSqlDbAdapter.test_sqltext, narrowed to the SQLite base algorithm.
    for values in ([1, 2, 3], (1, 2, 3), {1, 2, 3}, [1]):
        query = SqliteAdapter(None).prepare_sql('SELECT foobar FROM tab WHERE a = :test', {'test': values}, {})
        assert '__asq_l1_0' in query.sql
        assert query.params['__asq_l1_0'] == 1
        if len(values) > 1:
            assert '__asq_l1_1' in query.sql and query.params['__asq_l1_1'] == 2
    for value in (1, 'ciao'):
        query = SqliteAdapter(None).prepare_sql('SELECT foobar FROM tab WHERE a = :test', {'test': value}, {})
        assert query.params == {'test': value}
        assert '__asq_l1_0' not in query.sql


def test_original_double_colon_contracts():
    # Port of the four PostgreSQL TestPrepareSqlTextDoubleColon methods.
    driver = PostgresAdapter(None)
    sql = driver.prepare_sql('SELECT col::vector FROM t', {}, {}).sql
    assert '::vector' in sql and '%(vector)s' not in sql
    assert '%(id)s' in driver.prepare_sql('WHERE id = :id', {}, {}).sql
    sql = driver.prepare_sql('SELECT (1 - (emb <=> :target::vector)) AS sim WHERE x::text = :val', {}, {}).sql
    assert all(part in sql for part in ('%(target)s', '%(val)s', '::vector', '::text'))
    sql = driver.prepare_sql('WHERE col::text ILIKE :pattern AND num::integer > :threshold', {}, {}).sql
    assert all(part in sql for part in ('%(pattern)s', '%(threshold)s', '::text', '::integer'))


def test_collection_names_do_not_overwrite_scalars():
    sqlite = SqliteAdapter(None).prepare_sql('SELECT 1 IN :ids AND 3=:ids0', {'ids': [1, 2], 'ids0': 3}, {})
    pg = PostgresAdapter(None).prepare_sql('SELECT 1 IN :ids AND 3=:ids_0', {'ids': [1, 2], 'ids_0': 3}, {})
    assert sqlite.params == {'ids0': 3, '__asq_l1_0': 1, '__asq_l1_1': 2}
    assert pg.params == {'ids_0': 3, 'ids': [1, 2]}


@pytest.mark.parametrize('other', ['ids2', 'ids_more'])
@pytest.mark.parametrize('reverse', [False, True])
def test_postgres_collection_names_match_whole_parameters(other, reverse):
    pairs = [('ids', [10, 20]), (other, [30, 40])]
    params = dict(reversed(pairs) if reverse else pairs)
    before = deepcopy(params)
    query = PostgresAdapter(None).prepare_sql(
        f'SELECT id FROM invoice WHERE customer_id IN :ids AND agent_id NOT IN :{other}',
        params, {})
    assert query.sql == (
        'SELECT id FROM invoice WHERE customer_id = ANY(%(ids)s) '
        f'AND agent_id <> ALL(%({other})s)')
    assert query.params == params
    assert params == before


def test_postgres_repeated_collection_keeps_the_same_bindings():
    query = PostgresAdapter(None).prepare_sql(
        'SELECT id FROM invoice WHERE customer_id IN :ids OR agent_id in :ids',
        {'ids': [10, 20]}, {})
    assert query.sql == (
        'SELECT id FROM invoice WHERE customer_id = ANY(%(ids)s) '
        'OR agent_id = ANY(%(ids)s)')
    assert query.params == {'ids': [10, 20]}
