"""Genro-compatible encrypted columns, with a disposable SQLite database."""
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.fernet import InvalidToken
from genro_bag import Bag

from asqueel import AsqueelDb, SqlDatabaseConfig


def recipe():
    config = SqlDatabaseConfig()
    root = config.source.db('encrypted', implementation='sqlite')
    root.connection('main', database=':memory:')
    pkg = root.packages().package('app', sqlschema='main', sqlprefix=False)
    customer = pkg.table('customer', pkey='id')
    customer.column('id', dtype='L')
    customer.column('bank_account', encrypted='R')
    customer.column('registration_id', encrypted='Q')
    customer.column('access_token', encrypted='X')
    customer.column('payload', dtype='X', encrypted='R')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', dtype='L')
    invoice.column('customer_id', dtype='L').relation('customer.id')
    invoice.aliasColumn('bank', relation_path='@customer_id.bank_account')
    return config


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv('TEST_ASQUEEL_SECRET', 'fixture-key')
    shared = AsqueelDb(recipe(), encryption_key='env:TEST_ASQUEEL_SECRET')
    try:
        with shared.open() as session:
            session.execute('CREATE TABLE customer (id INTEGER PRIMARY KEY, bank_account TEXT, '
                            'registration_id TEXT, access_token TEXT, payload TEXT)').close()
            session.execute('CREATE TABLE invoice (id INTEGER PRIMARY KEY, customer_id INTEGER)').close()
            yield session
            session.abort()
    finally:
        shared.close()


def raw(db):
    cursor = db.execute('SELECT * FROM customer ORDER BY id')
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def test_write_and_read(db):
    table = db.table('app.customer')
    data = dict(bank_account='Èsempio', registration_id='Èsempio', access_token='token')
    table.insert(dict(data, id=1))
    table.sql_insert([dict(data, id=2), dict(id=3)])
    first, second, empty = raw(db)
    assert first['bank_account'].startswith('$R$')
    assert first['bank_account'] != second['bank_account']
    assert first['registration_id'] == second['registration_id'] == '$Q$cK4lRqGshiebC5EhxKne3bgEWq7fa8dh'
    assert first['access_token'] != second['access_token']
    assert db.encryptor.verify('token', first['access_token'])
    assert empty['access_token'] is None
    query = table.query(columns='$id,$bank_account AS bank,$access_token,$registration_id',
                        where='$registration_id=:reg', reg=db.encryptor.encrypt('Èsempio', 'Q'),
                        order_by='$id')
    assert [dict(r) for block in query.iterfetch(arraysize=1) for r in block] == [
        dict(id=i, bank='Èsempio', access_token=None, registration_id='Èsempio') for i in (1, 2)]
    assert query.fetchRecord()['bank'] == 'Èsempio'
    assert table.query(where='$id=1').fetchRecord()['access_token'] is None


def test_update_and_related_alias(db):
    table = db.table('app.customer')
    table.sql_insert(dict(id=1, bank_account='old', access_token='secret'))
    token = raw(db)[0]['access_token']
    table.update(dict(id=1, bank_account='new'))
    table.query(where='$id=1').sql_update(dict(registration_id='updated'))
    stored = raw(db)[0]
    assert stored['access_token'] == token
    assert stored['registration_id'] == db.encryptor.encrypt('updated', 'Q')
    assert db.encryptor.decrypt(stored['bank_account']) == 'new'
    invoice = db.table('app.invoice')
    invoice.sql_insert(dict(id=1, customer_id=1))
    result = invoice.query(columns='$bank,@customer_id.bank_account AS other').fetchRecord()
    assert result['bank'] == result['other'] == 'new'


def test_legacy_ciphertext_and_wrong_key(db):
    value = '$R$gAAAAABrIvTPNAttj045f9UBhOraCFa7k6-BRjne9YeqGgNPMgjKzCzlfSGgAxW3tYNqWUi8Ztm10hsMBOOKwJimlDFcFXBQow=='
    db.execute('INSERT INTO customer(id, bank_account) VALUES(1,:v)', dict(v=value)).close()
    table = db.table('app.customer')
    assert table.query().fetchRecord()['bank_account'] == 'Èsempio'
    wrong = type(db.encryptor)('other')
    with pytest.raises(InvalidToken):
        wrong.decrypt(value)
    with pytest.raises(InvalidTag):
        wrong.decrypt(db.encryptor.encrypt('test', 'Q'))


def test_missing_key_and_invalid_mode(monkeypatch):
    monkeypatch.delenv('GNR_ENCRYPTION_KEY', raising=False)
    shared = AsqueelDb(recipe())
    try:
        with shared.open() as session:
            with pytest.raises(ValueError, match='No encryption key'):
                session.table('app.customer').sql_insert(dict(id=1, bank_account='sensitive'))
    finally:
        shared.close()
    with pytest.raises(ValueError, match='encrypted must be'):
        SqlDatabaseConfig().source.db('test').packages().package('app').table('t').column('v', encrypted='Z')


def test_one_way_token_survives_record_round_trip(db):
    table = db.table('app.customer')
    table.insert(dict(id=1, access_token='old'))
    token = raw(db)[0]['access_token']
    record = dict(table.query().fetchRecord())
    record['bank_account'] = 'edited'
    table.update(record)
    assert raw(db)[0]['access_token'] == token
    table.sql_update(dict(id=1, access_token='new'))
    assert db.encryptor.verify('new', raw(db)[0]['access_token'])
    table.query(where='$id=1').sql_update(dict(access_token=None))
    assert raw(db)[0]['access_token'] is None


def test_composed_queries_and_bag(db):
    table = db.table('app.customer')
    table.sql_insert(dict(id=1, bank_account='bank', payload=Bag(dict(price=7))))
    assert raw(db)[0]['payload'].startswith('$R$')
    assert table.query(columns='#BAG($payload) AS doc').fetchRecord()['doc']['price'] == 7
    query = table.query(columns='$bank_account AS bank')
    assert query.query(columns='$bank AS renamed').fetchRecord()['renamed'] == 'bank'
    assert [r['bank'] for r in query.unionAll(query).fetch()] == ['bank', 'bank']
    with pytest.raises(ValueError, match='Incompatible encryption'):
        query.unionAll(table.query(columns='$access_token')).fetch()


@pytest.mark.parametrize('attrs', [dict(sql_default="'plaintext'"), dict(sql_value=":value")])
def test_database_generated_values_cannot_bypass_encryption(attrs):
    config = SqlDatabaseConfig()
    table = config.source.db('test').packages().package('app').table('t', pkey='id')
    table.column('id', dtype='L')
    table.column('v', encrypted='Q', **attrs)
    with pytest.raises(ValueError, match='database-generated'):
        config.validate_model()
