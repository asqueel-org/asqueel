"""A named selection is a read-only source for the ordinary SELECT compiler."""
import pytest

from asqueel.contracts import UnsupportedFeatureError
from tests import option_tables_support
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db


def declare(pkg):
    customer = pkg.table('customer', pkey='id')
    customer.column('id', dtype='L')
    customer.column('state', dtype='T')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', dtype='L')
    invoice.column('cid', dtype='L').relation('app.customer.id')
    invoice.column('amount', dtype='L', name_long='Total')
    invoice.column('label', dtype='T')


@pytest.fixture(autouse=True, params=['python', 'rust'])
def compiler(request, monkeypatch):
    from functools import partial
    from asqueel import AsqueelDb
    monkeypatch.setattr(option_tables_support, 'AsqueelDb', partial(AsqueelDb, read_compiler=request.param))


@pytest.fixture(params=IMPLEMENTATIONS)
def invoices(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare, declare_db=lambda db: db.options().cachedFetch()) as db:
        customers = db.table('app.customer')
        table = db.table('app.invoice')
        for i, state in enumerate(['VIC', 'NSW'], 1):
            customers.insert(dict(id=i, state=state))
        for i, (cid, amount, label) in enumerate([(1, 10, 'yes'), (1, 20, 'yes'), (2, 15, 'yes'),
                                                   (None, 17, 'yes'), (1, 900, 'no')], 1):
            table.insert(dict(id=i, cid=cid, amount=amount, label=label))
        db.commit()
        table.query('$id, $cid AS client, @cid.state AS state, $amount, $label, $amount * 2 AS doubled'
                    ).fetch(destinationName='grid:invoices')
        yield table


def test_group_current_selection(invoices):
    cached = invoices.cached('grid:invoices')
    assert cached.search('yes') == 4
    cached.sort('amount DESC')
    q = invoices.cached('grid:invoices').query(
        '$state, COUNT(*) AS n, SUM($amount) AS total', where='$amount >= :minimum',
        group_by='$state', having='SUM($amount) >= :threshold', order_by='total DESC, $state',
        limit=1, offset=1, sqlparams=dict(minimum=10, threshold=17))
    assert q.count() == 2
    assert q.fetch(row_factory=dict) == [dict(state=None, n=1, total=17)]
    assert cached.query('$amount', where='$state IS NULL AND $amount >= :minimum', minimum=10
                        ).fetch(row_factory=tuple) == [(17,)]
    assert cached.query('SUM($amount) AS total').fetch()[0]['total'] == 62
    assert cached.query('$state', distinct=True).count() == 3
    assert cached.query('$id', limit=1, offset=1).count() == 4


def test_projection_origin_and_navigation(invoices):
    cached = invoices.cached('grid:invoices')
    meta = {c['name']: c for c in cached.metadata}
    assert meta['client']['source'] == 'app.invoice.cid'
    assert meta['client']['relation']['target'] == 'app.customer'
    assert meta['client']['relation']['fields'] == ['client']
    assert meta['amount']['ui']['name_long'] == 'Total'
    assert meta['doubled']['kind'] == 'expression'
    assert meta['_rowidx']['kind'] == 'technical'
    invoices.db.table('app.customer').query(where='$id=1').sql_update({'state': 'WA'})
    invoices.db.commit()
    row = invoices.cached('grid:invoices').query('$state, @client.state AS live', where='$id=1').fetch()[0]
    assert (row['state'], row['live']) == ('VIC', 'WA')
    q = cached.query('@client.state AS region, SUM($amount) AS total', group_by='@client.state')
    assert q.count() == 3
    with pytest.raises(UnsupportedFeatureError):
        cached.query(for_update=True)
    with pytest.raises(UnsupportedFeatureError):
        cached.query().fetch(destinationName='grid:copy')


def test_grouped_snapshot_and_stale_handle(invoices):
    cached = invoices.cached('grid:invoices')
    invoices.query('$cid AS client, SUM($amount) AS total', group_by='$cid').fetch(destinationName='grid:invoices')
    with pytest.raises(ValueError, match='removed or replaced'):
        cached.query().count()
    cached = invoices.cached('grid:invoices')
    assert cached.metadata[1]['kind'] == 'aggregate'
    assert cached.query('@client.state AS state, $total', where='$client=1').fetch()[0]['total'] == 930


def test_reopen_projected_alias_and_filter_before_group(invoices):
    invoices.query('$cid AS ref, $amount').query('$ref AS buyer, $amount').fetch(destinationName='grid:derived')
    cached = invoices.cached('grid:derived')
    assert cached.metadata[0]['relation']['key'] == 'app.customer.id'
    q = cached.query('$buyer, $amount', where='$amount < :high', high=100).query(
        '@buyer.state AS region, SUM($amount) AS total', group_by='@buyer.state', order_by='total DESC', limit=1)
    assert q.count() == 3
    assert q.fetch(row_factory=tuple) == [('VIC', 30)]


def test_legacy_rows_have_no_inferred_relations(invoices):
    invoices.db.table('_asql_._asql_cached_fetch').query(where='$id=:key', key='grid:invoices').sql_update(
        dict(projection=None))
    invoices.db.commit()
    cached = invoices.cached('grid:invoices')
    assert all(c['relation'] is None for c in cached.metadata)
    assert cached.query('$client', where='$id=1').fetch()[0]['client'] == 1
    with pytest.raises(ValueError, match='relation'):
        cached.query('@client.state').fetch()


def test_stale_search_and_replaced_cache(invoices):
    cached = invoices.cached('grid:invoices')
    old = cached.query('$label, COUNT(*) AS n', group_by='$label')
    invoices.cached('grid:invoices').search('yes')
    with pytest.raises(ValueError, match='removed or replaced'):
        old.count()
    assert invoices.cached('grid:invoices').query('$label', distinct=True).count() == 1


def offices(pkg):
    office = pkg.table('office', pkey='identity')
    office.column('org', dtype='L')
    office.column('num', dtype='L')
    office.compositeColumn('identity', columns='org,num')
    sale = pkg.table('sale', pkey='id')
    for field in ('id', 'org', 'num'):
        sale.column(field, dtype='L')
    sale.compositeColumn('office', columns='org,num').relation('app.office.identity', relation_name='sales')


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_composite_owner_needs_every_key(implementation, tmp_path):
    with migrated_db(implementation, tmp_path, offices, declare_db=lambda db: db.options().cachedFetch()) as db:
        office = db.table('app.office')
        for org in (1, 2):
            office.insert(dict(org=org, num=7))
        db.table('app.sale').insert(dict(id=23, org=1, num=7))
        db.commit()
        office.query('$org AS parent, $num AS number').fetch(destinationName='grid:offices')
        cached = office.cached('grid:offices')
        rows = cached.query('$parent, @sales.count() AS n', order_by='$parent').fetch(row_factory=tuple)
        assert rows == [(1, 1), (2, 0)]
        office.query('$num AS number').fetch(destinationName='grid:partial')
        with pytest.raises(UnsupportedFeatureError, match='primary key'):
            office.cached('grid:partial').query('@sales.count() AS n').fetch()
