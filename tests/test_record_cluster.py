"""SqlTable.writeRecordCluster, as GenroPy crud.py:496-677 at 6fa90fcf52 (asqueel#144)."""
import sqlite3

import psycopg
import pytest
from genro_bag import Bag

from asqueel.contracts import UnsupportedFeatureError
from asqueel.errors import SaveException, TransactionStateError
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db
from tests.package_layout_support import write_layout

EVENTS = '''
    def trigger_onInserted(self, record):
        self.db.currentEnv.setdefault('events', []).append(('insert', self.name))

    def trigger_onUpdated(self, record, old_record=None):
        self.db.currentEnv.setdefault('events', []).append(('update', self.name))

    def trigger_onDeleted(self, record):
        self.db.currentEnv.setdefault('events', []).append(('delete', self.name))
'''

ADDRESS = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('address')
        tbl.options().sysFields()
        tbl.column('street')
''' + EVENTS

CUSTOMER = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('customer', invalidFields='invalid_fields')
        tbl.options().sysFields()
        tbl.column('name')
        tbl.column('city')
        tbl.column('invalid_fields')
        tbl.column('data', dtype='X')
        tbl.column('address_id', size='22').relation('app.address.id', relation_name='customers')
''' + EVENTS

INVOICE = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('invoice')
        tbl.options().sysFields()
        tbl.column('number', notnull=True)
        tbl.column('customer_id', size='22').relation('app.customer.id', relation_name='invoices',
                                                      onDelete='cascade')
        tbl.formulaColumn('owner_key', sql_formula='$customer_id', dtype='A').relation(
            'app.customer.id', relation_name='owned_invoices')

    def trigger_onInserting(self, record):
        if record['number'] == 'boom':
            raise ValueError('invoice boom refused')

    def trigger_onUpdating(self, record, old_record=None):
        if record['number'] == 'commit':
            self.db.commit()
''' + EVENTS

PROFILE = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('profile')
        tbl.options().sysFields()
        tbl.column('bio')
        tbl.column('customer_id', size='22', unique=True).relation(
            'app.customer.id', one_one=True, relation_name='profile')
''' + EVENTS

STRICT = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('strict', noChangeMerge=True)
        tbl.options().sysFields()
        tbl.column('name')
        tbl.column('city')
'''

LOOSE = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('loose', noTestForMerge=True)
        tbl.options().sysFields()
        tbl.column('name')
'''

DOC = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('doc', pkey='id')
        tbl.column('id', dtype='L')
        tbl.column('title')
'''

LINE = '''
class Table:
    def config_db(self, pkg):
        tbl = pkg.table('line', pkey='doc_pos')
        tbl.column('doc_id', dtype='L').relation('app.doc.id', relation_name='lines')
        tbl.column('pos', dtype='L')
        tbl.column('text')
        tbl.compositeColumn('doc_pos', columns='doc_id,pos')
'''

TABLES = dict(address=ADDRESS, customer=CUSTOMER, invoice=INVOICE, profile=PROFILE,
              strict=STRICT, loose=LOOSE, doc=DOC, line=LINE)


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, path=write_layout(tmp_path / 'app', **TABLES)) as db:
        yield db


def changes(*fields):
    """A cluster Bag: each field is ``(label, value)`` or ``(label, value, attributes)``."""
    bag = Bag()
    for field in fields:
        label, value, attrs = field if len(field) == 3 else (*field, {})
        bag.set_item([label], value, _attributes=attrs)
    return bag


def events(db):
    return db.currentEnv.pop('events', [])


def stored(db, table, pkey, columns):
    return dict(db.table(table).query(columns=columns, where='$id = :k', k=pkey).fetchRecord())


def last_ts(db, table, pkey):
    """The lastTS a form receives with the record."""
    return str(db.table(table).record(pkey).output('bag', resolver_one=False, resolver_many=False)['__mod_ts'])


def new_customer(db, **values):
    record = db.table('app.customer').insert(dict(values))
    db.commit()
    events(db)
    return record['id']


def update_by_other_user(db, table, pkey, **values):
    record = stored(db, table, pkey, '*')
    db.table(table).update(dict(record, **values), old_record=dict(record))
    db.commit()
    events(db)


# ----------------------------------------------------------------------
#  Split
# ----------------------------------------------------------------------

def test_split_removes_relation_nodes_and_recovers_a_missing_mode_from_the_model(db):
    cluster = changes(('name', 'Ada'), ('@address_id', changes(('street', 'Main'))),
                      ('@invoices', Bag(), {'mode': 'M'}), ('@profile', None))
    main, one, many = db.table('app.customer')._splitRecordCluster(cluster)
    assert main is cluster and list(cluster.keys()) == ['name']
    assert list(one) == ['address_id'] and list(many) == ['@invoices']


def test_a_virtual_relation_is_read_only(db):
    cluster = changes(('number', '1'), ('@owner_key', changes(('name', 'x')), {'mode': 'O'}))
    with pytest.raises(UnsupportedFeatureError, match='virtual relation is read-only'):
        db.table('app.invoice').writeRecordCluster(cluster, {'_newrecord': True})


def test_a_node_whose_mode_contradicts_the_model_is_refused(db):
    cluster = changes(('name', 'Ada'), ('@invoices', changes(('x', 1)), {'mode': 'O'}))
    with pytest.raises(ValueError, match="the model relation has mode 'M'"):
        db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True})


# ----------------------------------------------------------------------
#  New records and ordering
# ----------------------------------------------------------------------

def test_a_new_cluster_writes_related_one_then_main_then_reverse_one_one_and_many(db):
    rows = Bag()
    rows.set_item(['r1'], changes(('number', '1')), _attributes={'_newrecord': True})
    rows.set_item(['r2'], changes(('number', '2')), _attributes={'_newrecord': True})
    cluster = changes(
        ('name', 'Ada'),
        ('@address_id', changes(('street', 'Main')), {'mode': 'O', '_newrecord': True}),
        ('@profile', changes(('bio', 'hi')), {'mode': 'M', 'one_one': True, '_newrecord': True}),
        ('@invoices', rows, {'mode': 'M'}))
    attrs = {'_newrecord': True, '_pkey': '*newrecord*'}
    record = db.table('app.customer').writeRecordCluster(cluster, attrs)
    # As legacy, the relation nodes are taken from the last one: @invoices before @profile.
    assert events(db) == [('insert', 'address'), ('insert', 'customer'), ('insert', 'invoice'),
                          ('insert', 'invoice'), ('insert', 'profile')]
    assert len(record['id']) == 22 and record['__mod_ts'] is not None
    customer = stored(db, 'app.customer', record['id'], '$name,$address_id')
    assert customer['name'] == 'Ada'
    assert stored(db, 'app.address', customer['address_id'], '$street') == {'street': 'Main'}
    assert attrs['lastTS_address_id'] == last_ts(db, 'app.address', customer['address_id'])
    invoices = db.table('app.invoice').query(columns='$number,$customer_id', order_by='$number').fetch()
    assert [dict(r) for r in invoices] == [{'number': '1', 'customer_id': record['id']},
                                           {'number': '2', 'customer_id': record['id']}]
    profile = db.table('app.profile').query(columns='$bio,$customer_id').fetchRecord()
    assert dict(profile) == {'bio': 'hi', 'customer_id': record['id']}


def test_new_and_deleted_writes_nothing(db):
    cluster = changes(('name', 'Ada'))
    assert db.table('app.customer').writeRecordCluster(
        cluster, {'_newrecord': True, '_deleterecord': True}) is None
    assert db.table('app.customer').query().fetch() == []


def test_an_existing_related_one_propagates_its_key_and_lasts(db):
    address = db.table('app.address').insert({'street': 'Main'})
    db.commit()
    cluster = changes(('name', 'Ada'),
                      ('@address_id', changes(), {'mode': 'O', '_pkey': address['id']}))
    attrs = {'_newrecord': True}
    record = db.table('app.customer').writeRecordCluster(cluster, attrs)
    assert stored(db, 'app.customer', record['id'], '$address_id') == {'address_id': address['id']}
    assert attrs['lastTS_address_id'] == last_ts(db, 'app.address', address['id'])


# ----------------------------------------------------------------------
#  Existing records: optimistic merge
# ----------------------------------------------------------------------

def test_a_compatible_concurrent_edit_is_preserved(db):
    pkey = new_customer(db, name='Ada', city='Rome')
    ts = last_ts(db, 'app.customer', pkey)
    update_by_other_user(db, 'app.customer', pkey, city='Milan')
    cluster = changes(('name', 'Ada L.', {'oldValue': 'Ada'}))
    db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey, 'lastTS': ts})
    assert stored(db, 'app.customer', pkey, '$name,$city') == {'name': 'Ada L.', 'city': 'Milan'}
    assert events(db) == [('update', 'customer')]


def test_an_incompatible_concurrent_edit_is_refused_and_the_connection_is_rollback_only(db):
    pkey = new_customer(db, name='Ada')
    ts = last_ts(db, 'app.customer', pkey)
    update_by_other_user(db, 'app.customer', pkey, name='Bob')
    cluster = changes(('name', 'Ada L.', {'oldValue': 'Ada'}))
    with pytest.raises(SaveException, match='another user modified field name from Ada to Bob') as error:
        db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey, 'lastTS': ts})
    assert error.value.msgargs['fldname'] == 'name'
    with pytest.raises(TransactionStateError):
        db.commit()
    db.rollback()
    assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Bob'}


def test_without_lasts_the_fields_are_compared(db):
    pkey = new_customer(db, name='Ada')
    update_by_other_user(db, 'app.customer', pkey, name='Bob')
    with pytest.raises(SaveException):
        db.table('app.customer').writeRecordCluster(
            changes(('name', 'Ada L.', {'oldValue': 'Ada'})), {'_pkey': pkey})
    db.rollback()
    # The same value as the stored one is not a conflict.
    db.table('app.customer').writeRecordCluster(changes(('name', 'Bob', {'oldValue': 'Ada'})), {'_pkey': pkey})
    assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Bob'}


def test_an_unchanged_lasts_skips_the_field_comparison(db):
    pkey = new_customer(db, name='Ada')
    ts = last_ts(db, 'app.customer', pkey)
    cluster = changes(('name', 'Ada L.', {'oldValue': 'someone else'}))
    db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey, 'lastTS': ts})
    assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Ada L.'}


def test_a_bag_field_is_never_compared(db):
    pkey = new_customer(db, name='Ada')
    data = Bag()
    data['colour'] = 'red'
    cluster = changes(('data', data, {'_gnrbag': True, 'oldValue': 'stale'}))
    db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey})
    xml = db.table('app.customer').query(columns='$data', bagFields=True).fetchRecord()['data']
    assert Bag.from_xml(xml)['colour'] == 'red'


def test_no_change_merge_refuses_a_changed_lasts_even_for_compatible_edits(db):
    record = db.table('app.strict').insert({'name': 'Ada', 'city': 'Rome'})
    db.commit()
    ts = last_ts(db, 'app.strict', record['id'])
    update_by_other_user(db, 'app.strict', record['id'], city='Milan')
    with pytest.raises(SaveException, match='Another user modified the record'):
        db.table('app.strict').writeRecordCluster(
            changes(('name', 'Ada L.', {'oldValue': 'Ada'})), {'_pkey': record['id'], 'lastTS': ts})
    db.rollback()


def test_no_test_for_merge_on_the_table_overwrites(db):
    record = db.table('app.loose').insert({'name': 'Ada'})
    db.commit()
    update_by_other_user(db, 'app.loose', record['id'], name='Bob')
    db.table('app.loose').writeRecordCluster(changes(('name', 'Eve', {'oldValue': 'Ada'})),
                                             {'_pkey': record['id']})
    assert stored(db, 'app.loose', record['id'], '$name') == {'name': 'Eve'}


def test_no_test_for_merge_on_the_package_overwrites(tmp_path):
    path = write_layout(tmp_path / 'app', customer=CUSTOMER, address=ADDRESS)
    (tmp_path / 'app' / 'main.py').write_text(
        'class Package:\n    def config_attributes(self):\n        return {"noTestForMerge": True}\n')
    with migrated_db('sqlite', tmp_path, path=path) as db:
        pkey = new_customer(db, name='Ada')
        update_by_other_user(db, 'app.customer', pkey, name='Bob')
        db.table('app.customer').writeRecordCluster(changes(('name', 'Eve', {'oldValue': 'Ada'})),
                                                    {'_pkey': pkey})
        assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Eve'}


def test_a_lasts_for_a_table_without_lasts_is_refused(db):
    db.table('app.doc').insert({'id': 1, 'title': 'a'})
    with pytest.raises(ValueError, match='has no lastTS column'):
        db.table('app.doc').writeRecordCluster(changes(('title', 'b')), {'_pkey': 1, 'lastTS': 'x'})
    db.rollback()


def test_a_record_deleted_by_another_user_is_refused(db):
    pkey = new_customer(db, name='Ada')
    db.table('app.customer').delete(pkey)
    db.commit()
    with pytest.raises(SaveException, match='Another user deleted the record'):
        db.table('app.customer').writeRecordCluster(changes(('name', 'x')), {'_pkey': pkey})
    db.rollback()


# ----------------------------------------------------------------------
#  Delete
# ----------------------------------------------------------------------

def test_a_stale_delete_is_refused(db):
    pkey = new_customer(db, name='Ada')
    ts = last_ts(db, 'app.customer', pkey)
    update_by_other_user(db, 'app.customer', pkey, city='Milan')
    with pytest.raises(SaveException, match='Another user modified the record'):
        db.table('app.customer').writeRecordCluster(None, {'_pkey': pkey, '_deleterecord': True, 'lastTS': ts})
    db.rollback()
    assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Ada'}


def test_a_current_delete_runs_the_table_delete_and_its_cascade(db):
    pkey = new_customer(db, name='Ada')
    db.table('app.invoice').insert({'number': '1', 'customer_id': pkey})
    db.commit()
    events(db)
    ts = last_ts(db, 'app.customer', pkey)
    assert db.table('app.customer').writeRecordCluster(
        Bag(), {'_pkey': pkey, '_deleterecord': True, 'lastTS': ts}) is None
    assert events(db) == [('delete', 'invoice'), ('delete', 'customer')]
    assert db.table('app.customer').query().fetch() == []


# ----------------------------------------------------------------------
#  Related many: updates and removals
# ----------------------------------------------------------------------

def test_many_children_are_updated_inserted_and_removed(db):
    pkey = new_customer(db, name='Ada')
    keep = db.table('app.invoice').insert({'number': '1', 'customer_id': pkey})
    drop = db.table('app.invoice').insert({'number': '2', 'customer_id': pkey})
    gone = db.table('app.invoice').insert({'number': '3', 'customer_id': pkey})
    db.commit()
    events(db)
    rows = Bag()
    rows.set_item([keep['id']], changes(('number', '1b', {'oldValue': '1'})), _attributes={'_pkey': keep['id']})
    rows.set_item(['new'], changes(('number', '4')), _attributes={'_newrecord': True})
    rows.set_item([drop['id']], None, _attributes={'_pkey': drop['id'], '_deleterecord': True})
    removed = Bag()
    removed.set_item([gone['id']], None, _attributes={'_pkey': gone['id'], '_deleterecord': True})
    cluster = changes(('@invoices', rows, {'mode': 'M'}), ('@invoices_removed', removed, {'mode': 'M'}))
    db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey})
    numbers = db.table('app.invoice').query(columns='$number,$customer_id', order_by='$number').fetch()
    assert [dict(r) for r in numbers] == [{'number': '1b', 'customer_id': pkey},
                                          {'number': '4', 'customer_id': pkey}]
    # Only relation nodes changed: the main record is not updated.
    assert ('update', 'customer') not in events(db)


def test_composite_keys_are_propagated_and_addressed(db):
    rows = Bag()
    rows.set_item(['a'], changes(('pos', 1), ('text', 'one')), _attributes={'_newrecord': True})
    rows.set_item(['b'], changes(('pos', 2), ('text', 'two')), _attributes={'_newrecord': True})
    record = db.table('app.doc').writeRecordCluster(
        changes(('id', 7), ('title', 'doc'), ('@lines', rows, {'mode': 'M'})), {'_newrecord': True})
    assert record['id'] == 7
    rows = Bag()
    rows.set_item(['x'], changes(('text', 'TWO', {'oldValue': 'two'})), _attributes={'_pkey': '[7, 2]'})
    db.table('app.doc').writeRecordCluster(changes(('@lines', rows, {'mode': 'M'})), {'_pkey': 7})
    lines = db.table('app.line').query(columns='$doc_id,$pos,$text', order_by='$pos').fetch()
    assert [dict(r) for r in lines] == [{'doc_id': 7, 'pos': 1, 'text': 'one'},
                                        {'doc_id': 7, 'pos': 2, 'text': 'TWO'}]


# ----------------------------------------------------------------------
#  Transaction
# ----------------------------------------------------------------------

def test_a_failing_child_leaves_the_caller_transaction_rollback_only(db):
    rows = Bag()
    rows.set_item(['r1'], changes(('number', 'boom')), _attributes={'_newrecord': True})
    cluster = changes(('name', 'Ada'), ('@invoices', rows, {'mode': 'M'}))
    with pytest.raises(ValueError, match='invoice boom refused'):
        db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True})
    with pytest.raises(TransactionStateError):
        db.commit()
    db.rollback()
    assert db.table('app.customer').query().fetch() == []
    assert db.table('app.invoice').query().fetch() == []


def test_a_constraint_failure_in_a_child_rolls_back_the_whole_cluster(db):
    rows = Bag()
    rows.set_item(['r1'], changes(('number', None)), _attributes={'_newrecord': True})
    cluster = changes(('name', 'Ada'), ('@invoices', rows, {'mode': 'M'}))
    with pytest.raises((sqlite3.IntegrityError, psycopg.errors.NotNullViolation)):
        db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True})
    db.rollback()
    assert db.table('app.customer').query().fetch() == []


def test_the_cluster_never_commits(db):
    cluster = changes(('name', 'Ada'), ('@address_id', changes(('street', 'Main')),
                                        {'mode': 'O', '_newrecord': True}))
    db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True})
    db.rollback()
    assert db.table('app.customer').query().fetch() == []
    assert db.table('app.address').query().fetch() == []


def test_a_hook_cannot_commit_in_the_middle_of_a_cluster(db):
    pkey = new_customer(db, name='Ada')
    invoice = db.table('app.invoice').insert({'number': '1', 'customer_id': pkey})
    db.commit()
    rows = Bag()
    rows.set_item(['r'], changes(('number', 'commit', {'oldValue': '1'})), _attributes={'_pkey': invoice['id']})
    cluster = changes(('name', 'Ada L.', {'oldValue': 'Ada'}), ('@invoices', rows, {'mode': 'M'}))
    with pytest.raises(TransactionStateError, match='table write or hook in progress'):
        db.table('app.customer').writeRecordCluster(cluster, {'_pkey': pkey})
    db.rollback()
    assert stored(db, 'app.customer', pkey, '$name') == {'name': 'Ada'}


def test_invalid_fields_are_stored_and_cleared_on_correction(db):
    import json
    table = db.table('app.customer')
    record = table.writeRecordCluster(changes(('name', 'Ada')),
                                      {'_newrecord': True, '_invalidFields': {'city': 'required'}})
    key = record['id']
    assert json.loads(stored(db, 'app.customer', key, '$invalid_fields')['invalid_fields']) == {'city': 'required'}
    table.writeRecordCluster(changes(('city', 'Rome')), {'_pkey': key})
    assert stored(db, 'app.customer', key, '$invalid_fields')['invalid_fields'] is None


def test_new_related_one_updates_the_parent_even_without_scalar_changes(db):
    key = new_customer(db, name='Ada')
    cluster = changes(('@address_id', changes(('street', 'Via Roma')), {'mode': 'O', '_newrecord': True}))
    result = db.table('app.customer').writeRecordCluster(cluster, {'_pkey': key})
    address = result['address_id']
    assert stored(db, 'app.customer', key, '$address_id') == {'address_id': address}
    assert stored(db, 'app.address', address, '$street') == {'street': 'Via Roma'}


def test_persisted_xml_omits_cluster_tracking_attributes(db):
    data = changes(('colour', 'red', {'__old': 'blue', '_newrecord': True, 'label': 'Colour'}))
    cluster = changes(('name', 'Ada'), ('data', data, {'_gnrbag': True}))
    db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True})
    xml = db.table('app.customer').query(columns='$data', bagFields=True).fetchRecord()['data']
    assert '__old' not in xml and '_newrecord' not in xml
    assert Bag.from_xml(xml).get_node('colour').get_attr('label') == 'Colour'
    assert data.get_node('colour').get_attr('__old') == 'blue'


def test_debug_path_splits_relation_files(db, tmp_path):
    cluster = changes(('name', 'Ada'), ('@address_id', changes(('street', 'Main')),
                                        {'mode': 'O', '_newrecord': True}))
    folder = tmp_path / 'debug'
    db.table('app.customer').writeRecordCluster(cluster, {'_newrecord': True}, debugPath=folder)
    assert 'Ada' in (folder / 'customer.xml').read_text()
    assert 'Main' in (folder / 'address_id.xml').read_text()
