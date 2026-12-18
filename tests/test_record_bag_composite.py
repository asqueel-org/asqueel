"""Composite record keys and relations, including GenroPy 6fa90fcf52 typed keys."""
from datetime import date

import pytest
from genro_bag import Bag

from tests.option_tables_support import IMPLEMENTATIONS, migrated_db

DAY = date(2026, 1, 1)
# UtilsMixin.compositeKey and QueryMixin.relatedQueryPars on the legacy model.
FIRST = '["A.1", "2026-01-01::D"]'
SECOND = '["B", "2026-01-01::D"]'
ROW = '["A.1", "2026-01-01::D", 0]'


def declare(pkg):
    parent = pkg.table('invoice', pkey='identity')
    parent.column('company')
    parent.column('day', dtype='D')
    parent.compositeColumn('identity', columns='company,day')
    for name in ('line', 'receipt'):
        child = pkg.table(name, pkey='line_key' if name == 'line' else 'seq')
        child.column('org')
        child.column('issued', dtype='D')
        child.column('seq', dtype='L')
        child.compositeColumn('invoice_ref', columns='org,issued', unique=name == 'receipt').relation(
            'app.invoice.identity', relation_name=name, one_one=name == 'receipt')
        if name == 'line':
            child.compositeColumn('line_key', columns='org,issued,seq')


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        db.table('app.invoice').sql_insert([dict(company=c, day=d) for c, d in
                                            [('A.1', DAY), ('B', DAY), ('A.1', date(2026, 1, 2))]])
        db.table('app.line').sql_insert([dict(org=c, issued=d, seq=n) for c, d, n in
                                         [('A.1', DAY, 2), ('B', DAY, 0), ('A.1', DAY, 0),
                                          ('A.1', date(2026, 1, 2), 0)]])
        db.table('app.receipt').sql_insert([dict(org='A.1', issued=DAY, seq=7),
                                            dict(org='A.1', issued=None, seq=8)])
        db.commit()
        yield db


def record(db, name, key):
    return db.table('app.' + name).record(pkey=key).output(
        'bag', resolver_one='relOneResolver', resolver_many='relManyResolver')


def test_reverse_and_selection(db):
    invoice = record(db, 'invoice', FIRST)
    assert invoice['identity'] == FIRST
    assert invoice.get_node('@line').attr['_relation_value'] == FIRST
    assert invoice.get_node('@receipt').attr['one_one']
    invoice['company'] = 'B'
    assert invoice['@receipt']['seq'] == 7
    rows = invoice['@line']
    assert list(rows.keys()) == [ROW, '["A.1", "2026-01-01::D", 2]']
    row = rows.get_node([ROW])
    assert row.attr['_pkey'] == row.attr['_relation_value'] == ROW
    assert row.attr['_target_fld'] == 'app.line.line_key'
    assert row.value['seq'] == 0
    assert row.value['@invoice_ref']['company'] == 'A.1'
    assert list(Bag.from_tytx(rows.to_tytx()).keys()) == list(rows.keys())
    assert not record(db, 'invoice', SECOND)['@receipt']


def test_forward_edits(db):
    line = record(db, 'line', ROW)
    assert line.get_node('@invoice_ref').attr['_auto_relation_value'] == 'invoice_ref'
    assert line['invoice_ref'] == FIRST
    assert line['@invoice_ref']['company'] == 'A.1'
    line['org'] = 'B'
    assert line['invoice_ref'] == SECOND
    assert line['@invoice_ref']['company'] == 'B'
    line['invoice_ref'] = FIRST
    assert line['org'] == 'A.1' and line['line_key'] == ROW
    assert line['@invoice_ref']['company'] == 'A.1'
    line['issued'] = None
    assert line['invoice_ref'] is None and not line['@invoice_ref']
    assert not record(db, 'receipt', 8)['@invoice_ref']


def test_invalid_or_incomplete_key_never_becomes_a_prefix_lookup(db):
    line = record(db, 'line', ROW)
    for invalid in ('["B"]', '["B", 1, 2]', 'not JSON', '{}'):
        with pytest.raises(ValueError):
            line['invoice_ref'] = invalid
        assert line['org'] == 'A.1' and line['invoice_ref'] == FIRST
        with pytest.raises(ValueError):
            record(db, 'invoice', invalid)
    with pytest.raises(ValueError):
        record(db, 'invoice', '["A.1", null]')
    line['invoice_ref'] = '["B", null]'
    assert line['org'] == 'B' and line['issued'] is None
    assert not line['@invoice_ref']
    line['invoice_ref'] = '["missing", "2026-01-01::D"]'
    assert not line['@invoice_ref']


def test_switches_and_literal_row_label(db):
    invoice = db.table('app.invoice').record(FIRST)
    bag = invoice.output('bag', resolver_one=False)
    assert '@receipt' not in bag
    node = bag['@line'].get_node([ROW])
    assert node.resolver is None and node.value['line_key'] == ROW
    assert '@invoice_ref' not in node.value
    singles = invoice.output('bag', resolver_many=False)
    assert '@line' not in singles and singles['@receipt']['seq'] == 7


def test_composite_row_rechecks_membership(db):
    rows = record(db, 'invoice', FIRST)['@line']
    node = rows.get_node([ROW])
    node.set_attr(_pkey='["B", "2026-01-01::D", 0]', _relation_value=SECOND)
    assert node.value['org'] == 'A.1'
    db.table('app.line').delete(ROW)
    db.commit()
    assert not node.value


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_non_primary_composite_target_and_scalar_parent(implementation, tmp_path):
    def model(pkg):
        owner = pkg.table('owner', pkey='id')
        owner.column('id', dtype='L')
        owner.column('region')
        owner.column('number', dtype='L')
        owner.compositeColumn('address', columns='region,number', unique=True)
        item = pkg.table('item', pkey='identity')
        item.column('place')
        item.column('code', dtype='L')
        item.compositeColumn('identity', columns='place,code').relation(
            'app.owner.address', relation_name='addresses')
        item.column('owner_id', dtype='L').relation('app.owner.id', relation_name='items')

    with migrated_db(implementation, tmp_path, model) as ctx:
        owners = ctx.table('app.owner')
        items = ctx.table('app.item')
        text = 'A."B", C'
        owners.sql_insert([dict(id=n, region=text, number=n) for n in (1, 2)])
        items.sql_insert(dict(place=text, code=1, owner_id=1))
        ctx.commit()
        key = items.pkeyValue(dict(place=text, code=1))
        owner = record(ctx, 'owner', 1)
        assert owner['address'] == key
        assert owner['@addresses'].get_node([key]).value['@identity']['id'] == 1
        node = owner['@items'].get_node([key])
        assert node.value['identity'] == key
        items.sql_update(dict(owner_id=2), pkey=key)
        ctx.commit()
        assert not node.value
        assert record(ctx, 'owner', 2)['@items'].get_node([key]).value['owner_id'] == 2
