"""Model predicates in lazy record reads, in both directions."""
import pytest

from asqueel import RecordMultipleRowsError
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db


def declare(pkg):
    tier = pkg.table('tier', pkey='id')
    tier.column('id', dtype='L')
    tier.column('code')
    tier.column('lo', dtype='L')
    tier.column('hi', dtype='L')
    tier.column('owner', dtype='L').relation('app.customer.id', relation_name='tiers')
    customer = pkg.table('customer', pkey='id')
    customer.column('id', dtype='L')
    customer.column('category')
    bill = pkg.table('bill', pkey='id')
    bill.column('id', dtype='L')
    bill.column('amount', dtype='L')
    bill.column('kind')
    bill.column('buyer', dtype='L').relation('app.customer.id', relation_name='bills')
    bill.column('band', dtype='L').relation(
        'app.tier.id', relation_name='prices', between='$amount;@band.lo;@band.hi',
        many_order_by='$amount DESC')
    bill.column('inclusive', dtype='L').relation(
        'app.tier.id', relation_name='covered', cnd='#IN_RANGE($amount,@inclusive.lo,@inclusive.hi)')
    bill.column('by_code', dtype='L').relation(
        'app.tier.id', name='rate', relation_name='matches',
        join_on='$kind = @rate.code', cnd='$id = @rate.id', one_one=True)
    bill.column('assigned', dtype='L').relation(
        'app.tier.id', relation_name='assignments', cnd='$kind = @assigned.@owner.category')
    bill.column('discount', dtype='L').relation(
        'app.tier.id', relation_name='discounts',
        cnd='@buyer.category = @discount.code AND $amount >= @discount.lo')


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        db.table('app.tier').sql_insert([
            dict(id=1, code='A', lo=None, hi=10),
            dict(id=2, code='B', lo=10, hi=20),
            dict(id=3, code='$code', lo=20, hi=None)])
        db.table('app.customer').sql_insert([dict(id=1, category='B'), dict(id=2, category='A')])
        db.table('app.bill').sql_insert([
            dict(id=i, amount=n, kind=k, buyer=b) for i, n, k, b in
            [(1, 10, 'B', 1), (2, 19, 'A', 1), (3, 5, '$code', 2), (4, 20, None, 2)]])
        db.table('app.tier').sql_update(dict(id=2, owner=1))
        db.commit()
        yield db


def record(db, table, key, **options):
    return db.table('app.' + table).record(pkey=key, **options).output(
        'bag', resolver_one='relOneResolver', resolver_many='relManyResolver')


def test_between_uses_current_amount_and_snapshot_bounds(db):
    bill = record(db, 'bill', 1)
    assert bill['band'] is None
    assert bill['@band']['id'] == 2
    bill['amount'] = 5
    assert bill['@band']['id'] == 1
    bill['amount'] = 20
    assert bill['@band']['id'] == 3
    tier = record(db, 'tier', 2)
    tier['hi'] = 100
    rows = tier['@prices']
    assert list(rows.keys()) == ['2', '1']
    assert list(record(db, 'tier', 1)['@prices'].keys()) == ['3']
    assert list(record(db, 'tier', 3)['@prices'].keys()) == ['4']
    db.table('app.bill').sql_update(dict(id=1, amount=40))
    db.commit()
    assert not rows['1']


def test_inclusive_range_and_ambiguous_single(db):
    with pytest.raises(RecordMultipleRowsError):
        record(db, 'bill', 1)['@inclusive']
    assert record(db, 'bill', 2)['@inclusive']['id'] == 2
    assert list(record(db, 'tier', 1)['@covered'].keys()) == ['1', '3']


def test_join_on_wins_and_reverse_one_one(db):
    bill = record(db, 'bill', 1)
    assert bill['@rate']['id'] == 2
    bill['kind'] = '$code'
    assert bill['@rate']['id'] == 3
    tier = record(db, 'tier', 2)
    node = tier.get_node('@matches')
    assert node.attr['one_one'] and node.attr['_resolver_name'] == 'relOneResolver'
    node.set_attr(join_on='1=1', _relation_value=99)
    assert node.value['id'] == 1


def test_sibling_relation_and_permissions(db):
    allowed = {'app.tier', 'app.bill', 'app.customer'}
    def check(table, label):
        return table.fullname in allowed
    bill = record(db, 'bill', 1, authorize=check)
    assert bill['@discount']['id'] == 2
    bill['buyer'] = 2
    assert not bill['@discount']
    tier = record(db, 'tier', 2, authorize=check)
    rows = tier['@discounts']
    assert list(rows.keys()) == ['1', '2']
    allowed.remove('app.customer')
    with pytest.raises(PermissionError):
        rows['1']
    with pytest.raises(PermissionError):
        bill['@discount']


def test_extra_filter_and_cardinality_are_local_to_the_record(db):
    rec = db.table('app.tier').record(2)
    rec.setJoinCondition('app.bill.band', 'app.tier.id', '$tbl.amount = :n', one_one=True, n=19)
    tier = rec.output('bag', resolver_many=False)
    assert tier.get_node('@prices').attr['one_one'] is True
    assert tier['@prices']['id'] == 2
    assert '@prices' not in rec.output('bag', resolver_one=False)
    assert list(record(db, 'tier', 2)['@prices'].keys()) == ['2', '1']
    rec.setJoinCondition('app.bill.band', 'app.tier.id', '$tbl.amount = :n', n=5)
    assert not rec.output('bag')['@prices']
    assert tier['@prices']['id'] == 2


def test_extra_filter_also_applies_to_default_join_and_row_reads(db):
    conditions = {'@bills': dict(condition='$tbl.amount > :minimum', params=dict(minimum=10))}
    owner = record(db, 'customer', 1, joinConditions=conditions)
    rows = owner['@bills']
    assert list(rows.keys()) == ['2']
    db.table('app.bill').sql_update(dict(id=2, amount=9))
    db.commit()
    assert not rows['2']


def test_nested_dependency_is_lazy_and_fixed_on_reverse(db):
    reads = []
    def check(table, label):
        reads.append(table.fullname)
        return True
    tier = db.table('app.tier').record(2, authorize=check).output('bag', resolver_one=False)
    assert reads == ['app.tier']
    tier['owner'] = 2
    assert list(tier['@assignments'].keys()) == ['1']
    assert 'app.customer' in reads
    assert record(db, 'bill', 1)['@assigned']['id'] == 2


def test_direct_query_matches_record_predicates(db):
    rows = db.table('app.bill').query(columns='$id,@band.id AS tier', order_by='$id').fetch()
    assert [row['tier'] for row in rows] == [2, 2, 1, 3]
    rows = db.table('app.bill').query(columns='@inclusive.id AS tier', where='$id = 1',
                                      order_by='@inclusive.id').fetch()
    assert [row['tier'] for row in rows] == [1, 2]


def test_unbounded_and_nullable_conditions(db):
    db.table('app.tier').sql_insert(dict(id=9, code='C', lo=None, hi=None))
    db.table('app.bill').sql_insert(dict(id=5, amount=None, kind='C', buyer=2))
    db.commit()
    assert record(db, 'bill', 5)['@band']['id'] == 9
    assert record(db, 'bill', 5)['@inclusive']['id'] == 9
    assert len(record(db, 'tier', 9)['@prices']) == 5


def test_filter_parameters_are_server_side_and_literal(db):
    rec = db.table('app.tier').record(1)
    rec.setJoinCondition('app.bill.band', 'app.tier.id', '$tbl.kind = :wanted', wanted='$code')
    tier = rec.output('bag', resolver_many='children')
    assert list(tier['@prices'].keys()) == ['3']
    assert 'wanted' not in tier.to_xml()
    rec.setJoinCondition('app.bill.band', 'app.tier.id', '$tbl.kind = :missing')
    with pytest.raises(ValueError, match='Missing join parameter'):
        rec.output('bag')['@prices']


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_virtual_source_and_string_null_test(implementation, tmp_path):
    def model(pkg):
        group = pkg.table('category', pkey='id')
        group.column('id', dtype='L')
        group.column('code')
        item = pkg.table('item', pkey='id')
        item.column('id', dtype='L')
        item.column('code')
        item.formulaColumn('upper_code', sql_formula='UPPER($code)')
        item.column('category_id', dtype='L').relation(
            'app.category.id', relation_name='items',
            cnd='$upper_code IS NOT NULL AND $upper_code = @category_id.code')

    with migrated_db(implementation, tmp_path, model) as ctx:
        ctx.table('app.category').sql_insert(dict(id=1, code='A'))
        ctx.table('app.item').sql_insert(dict(id=2, code='a'))
        ctx.commit()
        assert record(ctx, 'item', 2)['@category_id']['id'] == 1
        assert list(record(ctx, 'category', 1)['@items'].keys()) == ['2']
