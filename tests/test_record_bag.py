"""Record Bag contract, including the selection row protocol of apphandler.related."""
import json
from pathlib import Path

import pytest

from asqueel import RecordNotFoundError
from asqueel.application_table import SqlQuery
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db


def declare(pkg):
    customer = pkg.table('customer', pkey='id')
    customer.column('id', dtype='L')
    customer.column('code', unique=True)
    customer.formulaColumn('upper_code', sql_formula='UPPER($code)')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', dtype='L')
    invoice.column('customer').relation('app.customer.code', relation_name='invoices',
                                        many_order_by='$id DESC', eager_one=True,
                                        resolver_kwargs={'lang': 'it'})
    product = pkg.table('product', pkey='id')
    product.column('id', dtype='L')
    product.column('name')
    line = pkg.table('line', pkey='id', order_by='$position')
    line.column('id', dtype='L')
    line.column('position', dtype='L')
    line.column('invoice_id', dtype='L').relation('app.invoice.id', relation_name='lines')
    line.column('product_id', dtype='L').relation('app.product.id', relation_name='lines')
    profile = pkg.table('profile', pkey='id')
    profile.column('id', dtype='L')
    profile.column('owner', dtype='L', unique=True).relation(
        'app.customer.id', one_one=True, relation_name='profile')


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        db.table('app.customer').sql_insert([dict(id=1, code='a'), dict(id=2, code='b')])
        db.table('app.invoice').sql_insert([dict(id=i, customer=v)
                                            for i, v in enumerate(['a', 'a', None], 1)])
        db.table('app.profile').sql_insert(dict(id=9, owner=1))
        db.table('app.product').sql_insert(dict(id=7, name='Book'))
        db.table('app.line').sql_insert([dict(id=i, invoice_id=2, product_id=7, position=pos)
                                        for i, pos in [(5, 1), (4, 1), (3, 2)]])
        db.commit()
        yield db


def named(db, table='customer', key=1, **kwargs):
    return db.table('app.' + table).record(pkey=key, **kwargs).output(
        'bag', resolver_one='relOneResolver', resolver_many='relManyResolver')


def test_lazy_selection(db, monkeypatch):
    queries = []
    original = SqlQuery._fetchall

    def trace(self, compiled):
        queries.append(self.table.fullname)
        return original(self, compiled)

    monkeypatch.setattr(SqlQuery, '_fetchall', trace)
    bag = named(db)
    assert bag['code'] == 'a'
    assert '_resolver=' not in bag.to_xml()
    assert '::RSLV:' not in str(bag.to_tytx())
    assert queries == ['app.customer']
    rows = bag['@invoices']
    assert list(rows.keys()) == ['2', '1']
    assert queries == ['app.customer', 'app.invoice']
    attrs = rows.get_node('2').attr
    assert attrs['_pkey'] == '2' and attrs['_relation_value'] == 2
    assert attrs['_resolver_name'] == 'relOneResolver'
    assert attrs['_target_fld'] == 'app.invoice.id'
    assert rows['2']['@customer']['code'] == 'a'
    assert queries[-2:] == ['app.invoice', 'app.customer']


def test_reverse_one_one(db):
    bag = named(db)
    bag['id'] = 2
    assert bag['@profile']['id'] == 9
    assert not named(db, key=2)['@profile']
    assert not named(db, key=2)['@invoices']


def test_fk_changes_and_missing(db):
    bag = named(db, 'invoice', virtual_columns='@customer.upper_code')
    assert bag['@customer']['upper_code'] == 'A'
    bag['customer'] = 'b'
    assert bag['@customer']['id'] == 2
    bag['customer'] = None
    assert not bag['@customer']
    bag['customer'] = 'missing'
    assert not bag['@customer']
    assert not named(db, 'invoice', 3)['@customer']
    with pytest.raises(RecordNotFoundError):
        named(db, key=99)
    assert not named(db, key=99, ignoreMissing=True)


def test_switches(db):
    record = db.table('app.customer').record(1)
    bag = record.output('bag', resolver_one=False)
    assert '@profile' not in bag and bag['@invoices']['1']['id'] == 1
    assert '@customer' not in db.table('app.invoice').record(1).output('bag', resolver_one=False)
    bag = record.output('bag', resolver_many=False)
    assert '@invoices' not in bag and bag['@profile']['id'] == 9
    assert not bag.get_node('@profile').attr.get('_resolver_name')


def test_access(db):
    allowed = {'app.customer', 'app.invoice'}
    bag = named(db, authorize=lambda table, source: table.fullname in allowed)
    bag.get_node('@invoices').set_attr(_target_fld='app.profile.id', _relation_value='b')
    rows = bag['@invoices']
    assert rows['2']['customer'] == 'a'
    allowed.clear()
    with pytest.raises(PermissionError):
        rows['2']
    with pytest.raises(PermissionError):
        bag['@profile']


def test_genropy_metadata(db):
    # Captured from the three SqlRecord._loadRecord_DynItem* methods with synthetic joiners.
    expected = json.loads((Path(__file__).parent / 'application_table/genropy_6fa90fcf52.json').read_text())
    actual = {}
    for bag in (named(db, sqlContextName='ctx'),
                named(db, 'invoice', virtual_columns='@customer.upper_code',
                      sqlContextName='ctx', storename='_main_db')):
        for node in json.loads(bag.to_json(typed=False)):
            if node['label'].startswith('@'):
                assert 'resolver' not in node and node['value'] is None
                actual[node['label']] = node['attr']
    assert actual == expected


def test_invoice_tree(db):
    invoice = named(db)['@invoices']['2']
    assert invoice.get_node('@lines').attr['_many_order_by'] == '$position'
    lines = invoice['@lines']
    assert list(lines.keys()) == ['4', '5', '3']
    assert lines['4']['@product_id']['name'] == 'Book'
    assert '_resolver=' not in lines.to_xml()


def test_selection_rechecks_membership(db):
    rows = named(db)['@invoices']
    rows.get_node('1').set_attr(_relation_value=2, _pkey='2')
    assert rows['1']['id'] == 1
    db.table('app.invoice').sql_update(dict(id=1, customer='b'))
    db.commit()
    assert not rows['1']


def test_invalid_options_and_denied_root(db):
    with pytest.raises(PermissionError):
        named(db, authorize=lambda table, source: False)
    with pytest.raises(ValueError, match='Unknown virtual column'):
        named(db, virtual_columns='code,unknown')
    with pytest.raises(TypeError):
        db.table('app.customer').record(1).output('bag', resolver_one=object())


def test_cached_relation_rechecks_permissions_and_context(db):
    allowed = {'app.customer', 'app.invoice'}
    invoice = named(db, 'invoice', authorize=lambda table, source: table.fullname in allowed)
    customer = invoice['@customer']
    assert invoice['@customer'] is customer
    invoice.get_node('@customer').reset_resolver()
    assert invoice['@customer'] is not customer
    customer = invoice['@customer']
    allowed.remove('app.customer')
    with pytest.raises(PermissionError):
        invoice['@customer']
    allowed.add('app.customer')
    db.currentEnv['locale'] = 'it-IT' if db.environment_snapshot()['locale'] != 'it-IT' else 'en-US'
    assert invoice['@customer'] is not customer
    invoice['customer'] = 'b'
    assert invoice['@customer']['id'] == 2


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_virtual_fk_and_store(implementation, tmp_path):
    def model(pkg):
        target = pkg.table('target', pkey='id')
        target.column('id', dtype='L')
        source = pkg.table('source', pkey='id')
        source.column('id', dtype='L')
        source.column('store')
        source.formulaColumn('next_id', sql_formula='$id + 1', dtype='L').relation(
            'app.target.id', storefield='store', relation_name='sources')

    with migrated_db(implementation, tmp_path, model) as db:
        db.table('app.target').sql_insert(dict(id=2))
        db.table('app.source').sql_insert(dict(id=1, store='_main_db'))
        db.commit()
        source = named(db, 'source', _storename='_main_db')
        assert source['next_id'] == 2
        attrs = source.get_node('@next_id').attr
        assert attrs['_storefield'] == 'store' and attrs['_storename'] == '_main_db'
        assert source['@next_id']['id'] == 2
        assert named(db, 'target', key=2)['@sources']['1']['id'] == 1


def test_mixed_switches_wire_and_cache(db):
    from genro_bag import Bag

    record = db.table('app.customer').record(1)
    customer = record.output('bag', resolver_one=True, resolver_many='children')
    rows = customer['@invoices']
    assert customer['@invoices'] is rows
    assert not rows.get_node('1').attr.get('_resolver_name')
    response = Bag()
    response.set_item('result', customer.for_wire())
    response.set_item('rows', rows.for_wire())
    assert '_resolver=' not in response.to_xml()
    assert '::RSLV:' not in response.to_json()
    assert response.get_node('result.@invoices').attr['_resolver_name'] == 'children'
    assert rows['1']['@customer']['code'] == 'a'
    singles = record.output('bag', resolver_one='record', resolver_many=True)
    assert singles['@invoices'].get_node('2').attr['_resolver_name'] == 'record'
    assert singles.get_node('@profile').attr['_resolver_name'] == 'record'
    assert not singles.get_node('@invoices').attr.get('_resolver_name')


@pytest.fixture(params=IMPLEMENTATIONS)
def visibility_db(request, tmp_path):
    def model(pkg):
        owner = pkg.table('owner', pkey='id')
        owner.column('id', dtype='L')
        owner.column('selected', dtype='L').relation('app.item.id', relation_name='owners')
        item = pkg.table('item', pkey='id')
        item.attr.update(partition_zone='zone', draftField='draft', logicalDeletionField='deleted')
        item.column('id', dtype='L')
        item.column('owner_id', dtype='L').relation('app.owner.id', relation_name='items')
        item.column('primary_for', dtype='L', unique=True).relation(
            'app.owner.id', one_one=True, relation_name='primary_item')
        item.column('zone')
        item.column('draft', dtype='B')
        item.column('deleted')

    with migrated_db(request.param, tmp_path, model) as db:
        owner = db.table('app.owner')
        owner.sql_insert([dict(id=i, selected=None) for i in range(1, 5)])
        db.table('app.item').sql_insert([
            dict(id=i, owner_id=1, primary_for=i, zone='B' if i == 2 else 'A',
                 draft=i == 3, deleted='removed' if i == 4 else None)
            for i in range(1, 5)], ignore_partition=True)
        for i in range(1, 5):
            owner.sql_update(dict(id=i, selected=i))
        db.commit()
        with db.tempEnv(current_zone='A'):
            yield db


def test_record_and_single_resolvers_use_legacy_visibility(visibility_db):
    db = visibility_db
    item = db.table('app.item')
    for key in (2, 3, 4):
        # Isolate each reason a normal query would hide the row.
        assert item.query(where='$id=:k', k=key).fetchRecord(ignoreMissing=True) is None
        assert item.record(key).output('bag')['id'] == key
        owner = named(db, 'owner', key=key)
        assert owner['@selected']['id'] == key
        assert owner['@primary_item']['id'] == key
    with db.tempEnv(current_zone=None, allowed_zone=['A']):
        assert [row['id'] for row in item.query().fetch()] == [1]
        assert item.record(2).output('bag')['id'] == 2


def test_collection_filters_and_single_row_reload(visibility_db):
    db = visibility_db
    owner = named(db, 'owner')
    rows = owner['@items']
    assert list(rows.keys()) == ['1']
    with db.tempEnv(current_zone='B'):
        assert list(owner['@items'].keys()) == ['2']
        # A previously selected row is now a single record, still bound to its owner.
        assert rows['1']['id'] == 1
    assert list(owner['@items'].keys()) == ['1']


def test_hidden_record_still_requires_authorization(visibility_db):
    db = visibility_db

    def allow_owner(table, source):
        return table.fullname == 'app.owner'

    with pytest.raises(PermissionError):
        named(db, 'item', key=2, authorize=allow_owner)
    owner = named(db, 'owner', key=2, authorize=allow_owner)
    for relation in ('@selected', '@primary_item'):
        with pytest.raises(PermissionError):
            owner[relation]
