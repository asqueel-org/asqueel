"""Dedicated links, shared registry and safe disposal on PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from psycopg import errors
from psycopg.conninfo import make_conninfo
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError


def model(dsn='', *, backend='postgres', enabled=True, customize=False, search=False):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation=backend, conninfo=dsn)
    pkg = root.packages().package('app', sqlschema='app', sqlprefix=False)
    doc = pkg.table('doc', pkey='id')
    doc.column('id', dtype='L')
    doc.options().attachments(enabled=enabled, types='PDF:Pdf', download=True)
    order = root.packages().package('other').table('orders', pkey='id')
    order.options().sysFields()
    order.options().attachments(enabled=enabled)
    if customize:
        link = pkg.table('doc_atc', pkey='id')
        link.column('internal', dtype='B')
    if search:
        root.options().fullTextCatalog()
        doc.column('title', dtype='T')
        doc.column('num', dtype='T')
        doc.options().numbering('num', format='D-$NNNN')
        doc.options().fullText('title', mode='document')
    return AsqueelDb(config)


@pytest.fixture
def shared(pg_database, pg_params):
    db = model(make_conninfo(dbname=pg_database.get_dbname(), **pg_params), customize=True)
    try:
        db.migrate()
        assert db.migrate()['empty']
        yield db
    finally:
        db.close()


def test_expansion():
    with pytest.raises(UnsupportedFeatureError):
        model(backend='sqlite')
    db = model(enabled=False)
    assert set(db.model.tables) == {'app.doc', 'other.orders'}
    db.close()
    db = model(customize=True)
    assert db.table('app.doc').attributes['atc_attachmenttable'] == 'app.doc_atc'
    link = db.table('app.doc_atc')
    assert {'atc_type', 'atc_download', 'internal', 'file_id', 'maintable_id', '_row_count'} <= set(link.columns)
    assert link.column('maintable_id').dtype == 'L'
    assert db.table('other.orders_atc').column('maintable_id').attributes['size'] == '22'
    assert db.table('app.doc').column('@atc_attachments.file_id') is link.column('file_id')
    db.close()


@pytest.mark.postgresql
def test_storage(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        file = db.table('_asql_.attachment_file').insert(dict(filepath='home:one', is_foreign_document=False))
        db.table('app.doc_atc').insert(dict(maintable_id=1, file_id=file['id']))
        db.commit()


def state(db, key):
    return db.table('_asql_.attachment_file').query(where='$id=:k', k=key).fetch()[0]


@pytest.mark.postgresql
def test_share_and_restore(shared):
    with shared.open() as db:
        doc, orders = db.table('app.doc'), db.table('other.orders')
        doc.insert(dict(id=1))
        order = orders.insert({})
        first = doc.addAttachment(1, filepath='home:one', internal=True, atc_type='PDF',
                                  file_metadata={'mimetype': 'application/pdf'})
        key = first['file_id']
        second = orders.addAttachment(order['id'], file_id=key, description='Copy')
        doc.addAttachment(1, external_url='https://example.org')
        db.commit()
        assert state(db, key)['ref_count'] == 2
        assert state(db, key)['mimetype'] == 'application/pdf'
        rows = doc.listAttachments(1)
        assert [r['filepath'] for r in rows] == ['home:one', None]
        assert rows[0]['internal']
        assert orders.listAttachments(order['id'])[0]['description'] == 'Copy'
        db.execute('DELETE FROM app.doc WHERE id=1').close()
        assert state(db, key)['ref_count'] == 1
        db.commit()
        orders.attachmentTable().delete(second)
        assert db.attachmentTrash().fetch()[0]['id'] == key
        db.rollback()
        assert not db.attachmentTrash().fetch()
        orders.delete(order)
        db.commit()
        assert [r['id'] for r in db.attachmentTrash().fetch()] == [key]
        doc.insert(dict(id=2))
        doc.addAttachment(2, file_id=key)
        db.commit()
        assert state(db, key)['orphan_since'] is None
        assert not db.attachmentTrash().fetch()


@pytest.mark.postgresql
def test_cleanup(shared, tmp_path):
    path = tmp_path / 'managed'
    path.write_text('file')
    before = datetime.now(timezone.utc)
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        key = doc.addAttachment(1, filepath=str(path))['file_id']
        doc.addAttachment(1, filepath='foreign', is_foreign_document=True)
        doc.addAttachment(1, external_url='https://example.org')
        db.table('_asql_.attachment_file').insert(dict(filepath='unused', is_foreign_document=False))
        db.commit()
        db.execute('TRUNCATE app.doc_atc').close()
        db.commit()
        assert [r['id'] for r in db.attachmentTrash().fetch()] == [key]
    assert not shared.emptyAttachmentTrash(lambda p: False, before=before)['failed']
    cutoff = datetime.now(timezone.utc)
    assert key in shared.emptyAttachmentTrash(lambda p: False, before=cutoff)['failed']
    with shared.open() as db:
        assert state(db, key)['deleting']
        with pytest.raises(errors.RaiseException, match='Attachment file unavailable'):
            db.table('app.doc').addAttachment(1, file_id=key)
        db.rollback()

    def remove(name):
        assert name == str(path)
        path.unlink(missing_ok=True)
        raise OSError('interrupted')

    assert shared.emptyAttachmentTrash(remove, before=cutoff)['failed'] == {key: 'interrupted'}
    assert not path.exists()
    assert shared.emptyAttachmentTrash(lambda p: path.unlink(missing_ok=True), before=cutoff)['removed'] == [key]
    with shared.open() as db:
        assert not db.attachmentTrash().fetch()
        assert len(db.table('_asql_.attachment_file').query().fetch()) == 3


@pytest.mark.postgresql
def test_replacement_and_guards(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        with pytest.raises(ValueError, match='Unknown attachment owner'):
            doc.addAttachment(8, filepath='missing')
        doc.insert(dict(id=1))
        doc.insert(dict(id=2))
        one = doc.addAttachment(1, filepath='first')
        two = doc.addAttachment(2, filepath='second')
        db.commit()
        with pytest.raises(ValueError, match='exactly one'):
            doc.addAttachment(2, file_id=one['file_id'], filepath='other')
        with pytest.raises(errors.UniqueViolation):
            doc.addAttachment(1, file_id=one['file_id'])
        db.rollback()
        # PostgreSQL 18 split RESTRICT (23001) from other FK violations (23503).
        version = int(db.execute('SHOW server_version_num').fetchone()[0])
        violation = errors.RestrictViolation if version >= 180000 else errors.ForeignKeyViolation
        with pytest.raises(violation):
            db.execute('DELETE FROM _asql_.attachment_file').close()
        db.rollback()
        for attachment in (one, two):
            assert state(db, attachment['file_id'])['ref_count'] == 1
        with pytest.raises(errors.RaiseException, match='immutable'):
            db.execute("UPDATE _asql_.attachment_file SET filepath='x'").close()
        db.rollback()
        with pytest.raises(errors.RaiseException, match='Invalid attachment state'):
            db.execute('UPDATE _asql_.attachment_file SET ref_count=0').close()
        db.rollback()
        db.execute('UPDATE app.doc_atc SET file_id=:k WHERE maintable_id=1', dict(k=two['file_id'])).close()
        db.execute('UPDATE app.doc SET id=3 WHERE id=1').close()
        db.commit()
        assert doc.listAttachments(3)[0]['file_id'] == two['file_id']
        assert state(db, two['file_id'])['ref_count'] == 2
        assert db.attachmentTrash().fetch()[0]['id'] == one['file_id']


@pytest.mark.postgresql
def test_workers_and_relink(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        keys = [doc.addAttachment(1, filepath=p)['file_id'] for p in ('one', 'two')]
        db.execute('DELETE FROM app.doc_atc').close()
        db.commit()
    cutoff = datetime.now(timezone.utc)
    with shared.open() as db:
        db.table('app.doc').addAttachment(1, file_id=keys[1])
        with ThreadPoolExecutor(max_workers=1) as pool:
            def concurrent(name):
                return pool.submit(shared.emptyAttachmentTrash, lambda p: False, before=cutoff).result(timeout=5)

            def remove(name):
                assert name == 'one'
                assert concurrent(name) == {'removed': [], 'failed': {}}

            assert shared.emptyAttachmentTrash(remove, before=cutoff)['removed'] == keys[:1]
        db.commit()
        assert state(db, keys[1])['ref_count'] == 1
        assert not db.attachmentTrash().fetch()


@pytest.mark.postgresql
def test_catalog(pg_database, pg_params):
    db = model(make_conninfo(dbname=pg_database.get_dbname(), **pg_params), search=True)
    try:
        with pytest.raises(ValueError, match='requires foreign keys'):
            db.migrate(foreignKeys=False)
        db.migrate()
        assert db.migrate()['empty']
    finally:
        db.close()


@pytest.mark.postgresql
def test_retention_and_limits(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        doc.addAttachment(1, filepath='one')
        doc.addAttachment(1, filepath='two')
        db.commit()
        db.execute('UPDATE app.doc_atc SET __del_ts=now()').close()
        assert not db.attachmentTrash().fetch()
        db.execute('DELETE FROM app.doc_atc').close()
        db.commit()
        cutoff = datetime.now(timezone.utc)
        with pytest.raises(ValueError, match='shared database'):
            db.emptyAttachmentTrash(print, before=cutoff)
    with pytest.raises(ValueError, match='timezone'):
        shared.emptyAttachmentTrash(print, before=datetime.now())
    with pytest.raises(ValueError, match='positive'):
        shared.emptyAttachmentTrash(print, before=cutoff, limit=0)
    removed = []
    assert len(shared.emptyAttachmentTrash(removed.append, before=cutoff, limit=1)['removed']) == 1
    assert len(shared.emptyAttachmentTrash(removed.append, before=cutoff, limit=1)['removed']) == 1
    assert sorted(removed) == ['one', 'two']


@pytest.mark.postgresql
def test_pending_trash_cannot_be_discarded_by_direct_delete(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        key = doc.addAttachment(1, filepath='pending')['file_id']
        db.execute('DELETE FROM app.doc_atc').close()
        db.commit()
        with pytest.raises(errors.RaiseException, match='Managed attachment still in trash'):
            db.execute('DELETE FROM _asql_.attachment_file WHERE id=:key', dict(key=key)).close()
        db.rollback()
        assert [row['id'] for row in db.attachmentTrash().fetch()] == [key]
    removed = []
    result = shared.emptyAttachmentTrash(removed.append, before=datetime.now(timezone.utc))
    assert result['removed'] == [key]
    assert removed == ['pending']


@pytest.mark.postgresql
def test_lazy_attachment(shared):
    with shared.open() as db:
        doc = db.table('app.doc')
        doc.insert(dict(id=1))
        first = doc.addAttachment(1, filepath='managed/first.pdf')
        second = doc.addAttachment(1, filepath='managed/second.pdf')
        db.commit()
        db.execute('UPDATE app.doc_atc SET __del_ts=now() WHERE id=:key', dict(key=second['id'])).close()
        db.commit()
        bag = doc.record(1).output('bag')
        rows = bag['@atc_attachments']
        assert list(rows.keys()) == [first['id']]
        assert rows.get_node([first['id']]).value['@file_id']['filepath'] == 'managed/first.pdf'
        hidden = doc.attachmentTable().record(second['id']).output('bag')
        assert hidden['@file_id']['filepath'] == 'managed/second.pdf'
        assert hidden['@maintable_id']['id'] == 1
        assert not db.attachmentTrash().fetch()
