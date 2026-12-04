"""Application-owned request boundaries on a reusable DB and worker thread."""
from uuid import uuid4

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn
from tests.package_layout_support import write_layout

ITEM = '''
class Table:
    def config_db(self, pkg):
        pkg.tables().table('item', pkey='id').columns().column('id', dtype='I')

    def trigger_onInserted(self, record):
        if self.db.currentEnv.get('fail_hook'):
            raise ValueError('hook failure')
'''


class Request:
    """Example application object, not a new Asqueel API."""
    def __init__(self, shared_db, user):
        self.shared_db, self.user = shared_db, user
        self._db = None

    @property
    def db(self):
        if self._db is None:
            self._db = self.shared_db
            self._db.clearCurrentEnv()
            self._db.updateEnv(user=self.user, locale='it_IT')
        return self._db

    def cleanup(self):
        try:
            # closeConnection() closes only the main connection: the channel 'auxiliary' rolls back here.
            with self.shared_db.tempEnv(connectionName='auxiliary'):
                self.shared_db.rollback()
            self.shared_db.closeConnection()
        finally:
            self.shared_db.clearCurrentEnv()


@pytest.mark.parametrize('backend', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgresql)])
@pytest.mark.parametrize('failure', ['application', 'hook', 'sql', 'before', 'after'])
def test_next_request_inherits_no_pending_work_or_context(tmp_path, backend, failure):
    schema = 'request_' + uuid4().hex
    path = write_layout(tmp_path / 'package', item=ITEM)

    class Configuration(SqlDatabaseConfig):
        def main(self, root):
            if backend == 'sqlite':
                database = root.db()
                database.connection(name=str(tmp_path / 'requests.db'), implementation='sqlite')
            else:
                database = root.db(implementation='postgres', conninfo=postgres_dsn())
            database.packages().package(schema, sqlschema=schema, sqlprefix=False, path=path)

    db = AsqueelDb(Configuration).open()
    trace = []

    def fail():
        raise ValueError('callback failure')

    try:
        if backend == 'postgres':
            db.execute(f'CREATE SCHEMA "{schema}"')
        db.execute(f'CREATE TABLE "{schema}".item (id INTEGER PRIMARY KEY)')
        db.commit()
        db.closeConnection()
        first = Request(db, 'alice')
        caught = None
        try:
            first.db.currentEnv['request_only'] = 'first'
            assert first.db.currentEnv['request_only'] == 'first'  # No reset on repeated access.
            with db.tempEnv(connectionName='auxiliary'):
                db.deferAfterCommit(lambda: trace.append('old auxiliary'))
            db.deferAfterCommit(lambda: trace.append('old main'))
            if failure == 'hook':
                db.currentEnv['fail_hook'] = True
            if failure == 'after':
                # Order matters: stop before a callback belonging to this request.
                db.rollback()
                db.deferAfterCommit(fail)
                db.deferAfterCommit(lambda: trace.append('unreached'))
            db.table(f'{schema}.item').insert({'id': 1})
            if failure == 'sql':
                db.table(f'{schema}.item').insert({'id': 1})
            elif failure == 'application':
                raise ValueError('request failure')
            elif failure == 'before':
                db.deferToCommit(fail)
            db.commit()
        except Exception as error:
            caught = error  # Application receives the error and chooses to end this request.
        finally:
            first.cleanup()
        assert caught is not None
        assert trace == []
        second = Request(db, 'bob')
        try:
            assert second.db.currentEnv == {'user': 'bob', 'locale': 'it_IT'}
            assert second.db is db
            assert [dict(row) for row in db.table(f'{schema}.item').query(columns='$id', order_by='$id').fetch()] == (
                [{'id': 1}] if failure == 'after' else [])
            db.rollback()
            db.table(f'{schema}.item').insert({'id': 2})
            db.deferAfterCommit(lambda: trace.append('new main'))
            db.commit()
            with db.tempEnv(connectionName='auxiliary'):
                db.execute('SELECT 1')
                db.commit()
            assert trace == ['new main']
        finally:
            second.cleanup()
        assert db.currentEnv == {}
    finally:
        try:
            db.closeConnection()
            if backend == 'postgres':
                db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                db.commit()
        finally:
            db.closeConnection()
