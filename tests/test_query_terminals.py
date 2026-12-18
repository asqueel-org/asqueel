"""Query terminals as legacy: fetch derivatives, cursors and fetchRecord (Macro 5, Phase 1)."""
import json
from collections import OrderedDict
from datetime import date

import pytest
from genro_bag import Bag

from asqueel import RecordMultipleRowsError, RecordNotFoundError
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db

ROWS = [
    {'code': 'c', 'grp': 'x', 'since': date(2026, 3, 1)},
    {'code': 'a', 'grp': 'y', 'since': date(2026, 1, 1)},
    {'code': 'b', 'grp': 'x', 'since': date(2026, 2, 1)},
]


def declare(pkg):
    customer = pkg.table('customer', pkey='id', order_by='$code')
    customer.column('id', dtype='serial')
    customer.column('code')
    customer.column('grp')
    customer.column('since', dtype='D')


@pytest.fixture(params=IMPLEMENTATIONS)
def customers(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        table = db.table('app.customer')
        table.sql_insert([dict(row) for row in ROWS])
        db.commit()
        yield table


def query(table, **kwargs):
    return table.query(columns='$id,$code,$grp,$since', **kwargs)


def test_fetch_pkeys_returns_the_primary_keys_in_query_order(customers):
    rows = query(customers).fetch()
    assert query(customers).fetchPkeys() == [row['id'] for row in rows]
    assert [row['code'] for row in rows] == ['a', 'b', 'c']


def test_fetch_as_dict_keys_rows_by_a_column(customers):
    result = query(customers).fetchAsDict(key='code')
    assert type(result) is dict
    assert sorted(result) == ['a', 'b', 'c']
    assert result['b']['grp'] == 'x'
    ordered = query(customers).fetchAsDict(key='code', ordered=True)
    assert type(ordered) is OrderedDict
    assert list(ordered) == ['a', 'b', 'c']
    pkeys = query(customers).fetchAsDict(key='code', pkeyOnly=True)
    assert pkeys['a'] == result['a']['id']


def test_fetch_as_dict_defaults_to_the_primary_key(customers):
    result = query(customers).fetchAsDict()
    assert sorted(result) == sorted(query(customers).fetchPkeys())


def test_fetch_as_bag_holds_one_node_per_row_with_the_row_as_attributes(customers):
    bag = query(customers).fetchAsBag(key='code')
    assert isinstance(bag, Bag)
    assert list(bag.keys()) == ['a', 'b', 'c']
    assert bag.getAttr('c', 'grp') == 'x'


def test_fetch_as_json_serialises_rows_and_dates_in_iso_format(customers):
    data = json.loads(query(customers).fetchAsJson())
    assert [row['code'] for row in data] == ['a', 'b', 'c']
    assert data[0]['since'] == '2026-01-01'


def test_fetch_grouped_lists_rows_per_key(customers):
    grouped = query(customers).fetchGrouped(key='grp')
    assert type(grouped) is dict
    assert [row['code'] for row in grouped['x']] == ['b', 'c']
    assert [row['code'] for row in grouped['y']] == ['a']
    ordered = query(customers).fetchGrouped(key='grp', ordered=True)
    assert type(ordered) is OrderedDict
    assert list(ordered) == ['y', 'x']
    bag = query(customers).fetchGrouped(key='grp', asBag=True)
    assert isinstance(bag, Bag)
    assert sorted(bag.keys()) == ['x', 'y']


def test_iterfetch_yields_chunks_of_rows(customers):
    chunks = list(query(customers).iterfetch(arraysize=2))
    assert [len(chunk) for chunk in chunks] == [2, 1, 0]
    assert [row['code'] for chunk in chunks for row in chunk] == ['a', 'b', 'c']


def test_cursor_and_servercursor_execute_the_query(customers):
    for cursor in (query(customers).cursor(), query(customers).servercursor()):
        rows = cursor.fetchall()
        cursor.close()
        assert len(rows) == 3


def test_fetch_record_returns_the_single_row(customers):
    row = query(customers, where='$code=:code', code='b').fetchRecord()
    assert row['grp'] == 'x'


def test_fetch_record_without_rows_raises_or_returns_none(customers):
    with pytest.raises(RecordNotFoundError):
        query(customers, where='$code=:code', code='zz').fetchRecord()
    assert query(customers, where='$code=:code', code='zz').fetchRecord(ignoreMissing=True) is None


def test_fetch_record_with_several_rows_raises_despite_the_table_order_by(customers):
    with pytest.raises(RecordMultipleRowsError):
        query(customers, where='$grp=:grp', grp='x').fetchRecord()


def test_fetch_record_with_an_explicit_order_by_takes_the_first_row(customers):
    row = query(customers, where='$grp=:grp', grp='x', order_by='$code DESC').fetchRecord()
    assert row['code'] == 'c'


def test_fetch_record_with_for_update_reads_the_row(customers):
    row = query(customers, where='$code=:code', code='a', for_update=True).fetchRecord()
    assert row['code'] == 'a'
    customers.db.rollback()


def test_record_bag_matches_fetch_record_for_scalar_columns(customers):
    row = query(customers, where='$code=:code', code='a').fetchRecord()
    bag = customers.record(pkey=row['id']).output('bag')
    assert isinstance(bag, Bag)
    assert {node.label: node.value for node in bag} == dict(row)


def test_delete_rereads_the_row_through_the_query_terminal(customers):
    pkey = query(customers, where='$code=:code', code='a').fetchRecord()['id']
    customers.delete({'id': pkey})
    customers.db.commit()
    assert query(customers, where='$code=:code', code='a').fetchRecord(ignoreMissing=True) is None


def test_fetch_reuses_compiled_statement_with_per_call_values(customers, monkeypatch, tmp_path):
    q = customers.query('$code', where='$grp=:group_name AND $code<>:skip', group_name='x', skip='c')
    compiled = q.compiled

    def unexpected(*args, **kwargs):
        pytest.fail('fetch must reuse the prepared statement')

    monkeypatch.setattr(q, '_compile', unexpected)
    assert [r['code'] for r in q.fetch(group_name='y')] == ['a']
    assert [r['code'] for r in q.fetch(sqlparams={'skip': 'b'})] == ['c']
    assert q.fetch(group_name=None) == []
    assert [r['code'] for r in q.fetch()] == ['b']
    assert q.compiled is compiled and q.sqlparams == {'group_name': 'x', 'skip': 'c'}
    path = tmp_path / 'override.csv'
    assert q.fetch(destination=path, group_name='y') == 1
    assert 'a' in path.read_text()


def test_fetch_rejects_nonbinding_overrides(customers):
    q = customers.query('$code', where='$grp=:g', g='x')
    with pytest.raises(ValueError, match='scalar parameter'):
        q.fetch(typo='a')
    with pytest.raises(ValueError, match='Collection'):
        q.fetch(sqlparams={'g': ['x', 'y']})
    for query_, name in [
        (customers.query('$code', where='$grp IN :groups', groups=['x']), 'groups'),
        (customers.query('$code', where='$grp=:field', field='$code'), 'field'),
        (customers.query('$code', where='$grp=:env_group_name'), 'env_group_name'),
    ]:
        with pytest.raises(ValueError, match='scalar parameter'):
            query_.fetch(sqlparams={name: 'y'})


def test_fetch_late_scalar_parameter(customers):
    q = customers.query('$code', where='$grp=:group_name')
    assert [r['code'] for r in q.fetch(group_name='x')] == ['b', 'c']
    with pytest.raises(ValueError, match='Missing query parameters: group_name'):
        q.fetch()
    assert q.fetch(group_name=None) == []


def test_fetch_combines_keywords_and_reserved_parameter_names(customers):
    q = customers.query('$code', where='$grp=:format AND $code<>:skip', format='y', skip='c')
    assert [r['code'] for r in q.fetch(skip='b', sqlparams={'format': 'x'})] == ['c']
    with pytest.raises(ValueError, match='Duplicate parameter declarations'):
        q.fetch(skip='b', sqlparams={'skip': 'c'})
    assert [r['code'] for r in q.fetch()] == ['a']


def test_unbound_placeholders_are_checked_per_execution(customers, tmp_path):
    q = customers.query('$code', where='$grp=:group_name AND $code<>:skip')
    compiled = q.compiled
    assert compiled.missing_parameters == ('group_name', 'skip')
    for terminal in (q.fetch, q.count, q.execute, q.cursor, q.fetchRecord):
        with pytest.raises(ValueError, match='Missing query parameters: group_name, skip'):
            terminal()
    with pytest.raises(ValueError, match='Missing query parameters: skip$'):
        q.fetch(group_name=None)
    with pytest.raises(ValueError, match='group_name, skip'):
        q.fetch(destination=tmp_path / 'missing.csv')
    assert not (tmp_path / 'missing.csv').exists()
    assert [r['code'] for r in q.fetch(group_name='x', skip='c')] == ['b']
    assert q.compiled is compiled
    with pytest.raises(ValueError, match='group_name, skip'):
        q.fetch()


def test_explicit_none_and_missing_in_different_query_scopes(customers):
    q = customers.query('$code', where='$grp=:g', g=None)
    assert q.fetch() == []
    assert [r['code'] for r in q.fetch(g='y')] == ['a']
    missing = customers.query('$code', where='$grp=:g')
    with pytest.raises(ValueError, match='Missing query parameters: g'):
        (q | missing).fetch()


def test_count_reuses_its_own_statement_and_reexecutes(customers, monkeypatch):
    q = query(customers, where='$grp=:g', g='x')
    assert q.count() == 2
    assert len(q.fetch(g='y')) == 1

    def unexpected(*args, **kwargs):
        pytest.fail('A repeated count or fetch must not recompile')

    monkeypatch.setattr(q, '_compile', unexpected)
    assert q.count(g='y') == 1
    assert q.count(sqlparams={'g': None}) == 0
    assert q.count() == 2
    customers.sql_insert({'code': 'd', 'grp': 'x', 'since': date(2026, 4, 1)})
    assert q.count() == 3
    assert len(q.fetch()) == 3


def test_count_binds_only_surviving_placeholders(customers):
    q = customers.query('$code, CAST(:extra AS TEXT) AS label', where='$grp=:g')
    assert q.count(g='x') == 2
    with pytest.raises(ValueError, match='Missing query parameters: g'):
        q.count()
    with pytest.raises(ValueError, match='extra'):
        q.fetch(g='x')
    assert len(q.fetch(g='x', extra='ok')) == 2
    grouped = customers.query('$grp', group_by='$grp', having='COUNT(*)>=:minimum')
    assert grouped.count(minimum=1) == 2
    assert grouped.count(minimum=2) == 1


def test_all_result_shapes_accept_execution_values(customers):
    q = query(customers, where='$grp=:g')
    ids = [r['id'] for r in q.fetch(g='x')]
    assert q.fetchPkeys(g='x') == ids
    assert list(q.fetchAsDict(key='code', ordered=True, g='x')) == ['b', 'c']
    assert q.fetchAsBag(key='code', g='y').keys() == ['a']
    assert [r['code'] for r in json.loads(q.fetchAsJson(g='x'))] == ['b', 'c']
    assert list(q.fetchGrouped(key='grp', g='y')) == ['y']
    assert q.fetchRecord(g='y')['code'] == 'a'
    first = query(customers, where='$grp=:g', order_by='$code')
    assert first.fetchRecord(g='x')['code'] == 'b'
    assert first.fetchRecord(g='y')['code'] == 'a'
    assert first.fetchRecord(ignoreMissing=True, g=None) is None
    with pytest.raises(ValueError, match='Missing query parameters: g'):
        first.fetchRecord()


def test_cursor_and_chunk_bindings_are_isolated(customers):
    q = query(customers, where='$grp=:g')
    for terminal in (q.execute, q.cursor, q.servercursor):
        cursor = terminal(g='x')
        try:
            assert [r['code'] for r in cursor.fetchall()] == ['b', 'c']
        finally:
            cursor.close()
    _, chunks = q.serverfetch(1, g='y')
    assert [r['code'] for chunk in chunks for r in chunk] == ['a']
    assert [r['code'] for chunk in q.iterfetch(arraysize=1, g='x') for r in chunk] == ['b', 'c']
    with pytest.raises(ValueError, match='Missing query parameters: g'):
        list(q.iterfetch())


def test_result_options_do_not_consume_sql_parameters(customers):
    q = query(customers, where='$grp=:key AND $code<>:destination')
    assert list(q.fetchAsDict(key='code', sqlparams={'key': 'x'}, destination='b')) == ['c']
    with pytest.raises(ValueError, match='Duplicate parameter'):
        q.count(key='x', sqlparams={'key': 'y'}, destination='b')


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_many_exists_counts_parents_and_preserves_duplicate_amounts(implementation, tmp_path):
    def model(pkg):
        customer = pkg.table('customer', pkey='id')
        customer.column('id', dtype='L')
        invoice = pkg.table('invoice', pkey='id')
        invoice.column('id', dtype='L')
        invoice.column('customer_id', dtype='L').relation('app.customer.id', relation_name='invoices')
        invoice.column('amount', dtype='L')
        customer.virtualRelation('large', relation='@invoices', condition='$amount>100')

    with migrated_db(implementation, tmp_path, model) as db:
        customers = db.table('app.customer')
        customers.sql_insert([dict(id=i) for i in (1, 2, 3)])
        db.table('app.invoice').sql_insert([
            dict(id=i, customer_id=owner, amount=amount)
            for i, (owner, amount) in enumerate([(1, 80), (1, 120), (1, 150), (1, 150), (2, 90)], 1)])
        db.commit()
        selected = customers.query('$id', where='@invoices.exists($amount>:minimum)', order_by='$id')
        assert selected.fetchPkeys(minimum=100) == [1]
        assert selected.count(minimum=100) == 1
        assert selected.count(minimum=80) == 2
        assert selected.count(minimum=150) == 0
        totals = customers.query('$id, @large.count() AS n, @large.sum($amount) AS total',
                                 where='@large.exists()')
        assert [dict(row) for row in totals.fetch()] == [dict(id=1, n=3, total=420)]
