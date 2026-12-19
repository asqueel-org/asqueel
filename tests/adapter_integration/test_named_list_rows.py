"""The same public row contract on every supported data dialect."""
from copy import deepcopy
import json

import pytest
from genro_toolbox import NamedList

from tests.query_completion_support import shop as _shop

shop = _shop


def test_fetch_has_named_positional_mutable_rows(shop):
    query = shop.query(columns='$id AS code,$note AS label', order_by='$id', limit=2)
    rows = query.fetch()
    assert type(rows) is list and all(type(r) is NamedList for r in rows)
    first, second = rows
    assert first._index is second._index
    assert first.keys() == ['code', 'label']
    assert first[0] == first['code'] == 10
    assert first[-1] == first['label'] == 'First order'
    assert first[:] == list(first) == [10, 'First order']
    assert 'code' in first and 10 not in first  # Membership refers to names, not values.
    assert first.get('missing', 'default') == 'default'
    assert second[1] is second['label'] is None
    first['label'] = 'edited'
    assert first[1] == 'edited'
    first[0] = 123
    assert first['code'] == 123
    first.update({'label': 'updated'})
    assert dict(first) == {'code': 123, 'label': 'updated'}
    assert first.values() == (123, 'updated')
    assert deepcopy(first) == first
    assert json.loads(json.dumps(first)) == [123, 'updated']
    assert json.loads(json.dumps(dict(first))) == {'code': 123, 'label': 'updated'}
    assert query.fetch()[0]['code'] == 10  # No write and no cached result.


def test_dynamic_column_uses_shared_legacy_index_only_within_result(shop):
    query = shop.query(columns='$id', order_by='$id', limit=2)
    rows = query.fetch()
    rows[0]['local'] = 'a'
    assert rows[0][1] == 'a'
    assert 'local' in rows[1] and rows[1]['local'] is None
    assert len(rows[1]) == 1  # The sibling value list is not silently grown.
    rows[1]['local'] = 'b'
    assert rows[1][1] == 'b' and rows[0]['local'] == 'a'
    again = query.fetch()
    assert 'local' not in again[0]
    assert again[0]._index is not rows[0]._index
    assert query.compiled.columns[0].name == 'id'


def test_raw_compiled_and_empty_result_metadata(shop):
    query = shop.query(columns='$note AS "Note value",$id AS "ID"', where='$id=11')
    for result in [query.execute(), shop.db.execute(query.compiled),
                   shop.db.execute('SELECT NULL AS "Note value", 11 AS "ID"')]:
        names = [column[0] for column in result.description]
        row = result.fetchall()[0]
        assert type(row) is NamedList
        assert row.keys() == ['Note value', 'ID']
        assert row[0] is None and row[1] == 11
        assert row['ID'] == 11
        assert names == row.keys()
    empty = shop.query(columns='$id AS code', where='1=0').execute()
    assert empty.fetchall() == []
    assert [column[0] for column in empty.description] == ['code']


def test_returning_dict_and_fetch_record_named_list_keep_their_declared_interfaces(shop):
    table = shop.db.table('sales.customer')
    values = {'id': 99, 'name': 'Test'}
    result = table.insert(values)
    assert result is values and type(result) is dict
    record = table.query(where='$id = :id', id=99).fetchRecord()
    assert type(record) is NamedList and record['name'] == 'Test'
    record['name'] = 'copied'
    assert table.query(where='$id = :id', id=99).fetchRecord()['name'] == 'Test'
    assert table.query(where='$id = :id', id=99).sql_update({'name': 'Saved'}) == 1
    assert table.query(where='$id = :id', id=99).fetchRecord()['name'] == 'Saved'


def test_duplicate_names_rejected_consistently(shop):
    with pytest.raises(ValueError, match='unique names'):
        shop.db.execute('SELECT 1 AS duplicate, 2 AS duplicate')


@pytest.mark.parametrize('method', ['cursor', 'servercursor'])
def test_local_column_between_driver_batches(shop, method):
    query = shop.query(columns='$id,$note', order_by='$id', limit=3)
    cursor = getattr(query, method)()
    try:
        first = cursor.fetchone()
        first['local'] = 'edited'
        second, = cursor.fetchmany(1)
        third, = cursor.fetchall()
        assert cursor.fetchone() is None
        assert type(first) is type(second) is type(third) is NamedList
        assert first._index is second._index is third._index
        assert [row['id'] for row in (first, second, third)] == [10, 11, 12]
        assert second['note'] is None
        assert second['local'] is third['local'] is None
        third['local'] = 'next'
        assert first['local'] == 'edited'
    finally:
        cursor.close()


def test_fetch_row_factory_is_per_call(shop, monkeypatch):
    from dataclasses import dataclass
    from asqueel import runtime

    @dataclass
    class Item:
        code: int
        label: str | None

    query = shop.query(columns='$id AS code,$note AS label', where='$id IN :ids', order_by='$id')
    compiled = query.compiled
    with monkeypatch.context() as patch:
        patch.setattr(runtime, '_named_row_maker', lambda _: pytest.fail('unexpected NamedList'))
        pairs = query.fetch(row_factory=tuple, ids=[10, 11])
        assert type(pairs) is list and all(type(row) is tuple for row in pairs)
        assert pairs == [(10, 'First order'), (11, None)]
        assert query.fetch(row_factory=dict, ids=[11]) == [{'code': 11, 'label': None}]
        assert query.fetch(row_factory=Item, ids=[11]) == [Item(11, None)]
        assert query.fetch(row_factory=tuple, ids=[]) == []
    assert query.compiled is compiled
    assert type(query.fetch(ids=[10])[0]) is NamedList
    assert type(query.fetch(row_factory=NamedList, ids=[10])[0]) is NamedList


def test_row_factory_reserved_name_and_errors(shop, monkeypatch):
    query = shop.query(columns='$id', where='$id=:row_factory')
    assert query.fetch(row_factory=tuple, sqlparams={'row_factory': 10}) == [(10,)]

    def unexpected_execution(*args, **kwargs):
        pytest.fail('invalid fetch options reached the driver')

    with monkeypatch.context() as patch:
        patch.setattr(shop.db.adapter, 'execute', unexpected_execution)
        with pytest.raises(TypeError, match='row_factory'):
            query.fetch(row_factory='tuple')
        for options in ({'destination': 'unused'}, {'destinationName': 'user:unused'}):
            with pytest.raises(ValueError, match='row_factory'):
                query.fetch(row_factory=tuple, **options)


def test_factory_failure_preserves_pending_write_and_closes_cursor(shop, monkeypatch):
    from asqueel.runtime import SqlCursor

    shop.db.execute(f'INSERT INTO {shop.invoice_sql} (id, total) VALUES (16, 1)').close()
    query = shop.query(columns='$id', where='$id IN (10,16)', order_by='$id')
    closed = []
    close = SqlCursor.close

    def track_close(cursor):
        close(cursor)
        closed.append(cursor)

    seen = []

    def fail_on_second(*, id):
        assert len(closed) == 1
        seen.append(id)
        if id == 16:
            raise RuntimeError('custom factory')
        return id

    with monkeypatch.context() as patch:
        patch.setattr(SqlCursor, 'close', track_close)
        with pytest.raises(RuntimeError, match='custom factory'):
            query.fetch(row_factory=fail_on_second)
    assert seen == [10, 16]
    assert query.fetch(row_factory=tuple) == [(10,), (16,)]
    shop.db.rollback()
    assert query.fetch(row_factory=tuple) == [(10,)]


def test_factory_aliases_and_nested_reads(shop):
    query = shop.query(columns='$note AS "Note value",$id AS "ID"', where='$id=:key')
    assert query.fetch(row_factory=tuple, key=11) == [(None, 11)]
    assert query.fetch(row_factory=dict, key=11) == [{'Note value': None, 'ID': 11}]

    def read_again(**fields):
        assert list(fields) == ['Note value', 'ID']
        return fields['ID'], query.fetch(row_factory=tuple, key=10)[0][0]

    assert query.fetch(row_factory=read_again, key=11) == [(11, 'First order')]
    assert query.fetch(row_factory=read_again, key=99) == []
    assert type(query.fetch(key=10)[0]) is NamedList


def test_row_factory_reaches_driver_and_fallback(shop, monkeypatch):
    adapter = shop.db.adapter
    install = adapter.install_row_maker
    installed = []

    def track(cursor, maker):
        assert install(cursor, maker)
        installed.append(maker)
        return True

    query = shop.query(columns='$id', where='$id=10')
    monkeypatch.setattr(adapter, 'install_row_maker', track)
    assert query.fetch(row_factory=tuple) == [(10,)]
    assert installed == [tuple]
    assert query.fetch(row_factory=dict) == [{'id': 10}]
    assert installed[1]((10,)) == {'id': 10}
    monkeypatch.setattr(adapter, 'install_row_maker', None)
    assert query.fetch(row_factory=tuple) == [(10,)]
    assert query.fetch(row_factory=dict) == [{'id': 10}]
    assert type(query.fetch()[0]) is NamedList
