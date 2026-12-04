"""asqueel#56: a host hands each call its main ContextDb and closes it at the end of the call."""
import contextvars
import logging

import pytest

from asqueel import AsqueelDb, AsqueelDbMixin, ContextDb, SqlDatabaseConfig, TransactionStateError


class Server(AsqueelDbMixin):
    @property
    def asqueel_owner_name(self):
        return ''

    def asqueel_owner(self, name):
        return self


def recipe(path):
    class Recipe(SqlDatabaseConfig):
        def main(self, root):
            db = root.db('hosted')
            db.connection(name=str(path), implementation='sqlite')
            item = db.packages().package('app', sqlschema='app', sqlprefix=False).tables().table('item', pkey='id')
            columns = item.columns()
            columns.column('id', dtype='L')
            columns.column('owner', dtype='T')
    return Recipe


@pytest.fixture
def server(tmp_path):
    host = Server()
    shared = host.set_asqueel_db('default', recipe(tmp_path / 'main.db'))
    setup = shared.open()
    try:
        setup.migrate()
        setup.commit()
    finally:
        setup.close()
    yield host
    shared.close()


def legacy_function(db):
    """Ported genropy code: it receives a db and calls it as a GenroPy db."""
    db.table('app.item').insert({'id': 1, 'owner': 'legacy'})
    db.commit()
    return db.table('app.item').query(columns='$owner').fetch()[0]['owner']


def test_the_host_hands_the_main_session_of_the_call(server):
    db = server.db
    assert isinstance(db, ContextDb)
    assert server.db is db
    assert server.get_db() is db
    assert server.get_db('default') is db
    server.release_databases()


def test_ported_code_runs_on_the_session_and_fails_on_the_shared_database(server):
    assert legacy_function(server.db) == 'legacy'
    server.release_databases()
    with pytest.raises(TransactionStateError):
        legacy_function(server.asqueel_dbs['default'])


def test_release_closes_the_sessions_of_the_call(server):
    db = server.db
    db.execute('SELECT 1').close()
    server.release_databases()
    with pytest.raises(TransactionStateError):
        db.execute('SELECT 1')
    fresh = server.db
    assert fresh is not db
    server.release_databases()


def test_release_rolls_back_uncommitted_work_with_a_warning(server, caplog):
    server.db.table('app.item').insert({'id': 1, 'owner': 'lost'})
    with caplog.at_level(logging.WARNING, logger='asqueel.application'):
        server.release_databases()
    assert 'closed with uncommitted work' in caplog.text
    assert server.db.table('app.item').query(columns='$id').fetch() == []
    server.release_databases()


def test_each_call_takes_its_own_session(server):
    first = contextvars.Context().run(lambda: server.db)
    second = contextvars.Context().run(lambda: server.db)
    assert first is not second
    first._close(warn=True)
    second._close(warn=True)


def test_the_host_object_has_no_close_no_abort_and_no_with(server):
    db = server.db
    with pytest.raises(AttributeError, match='open'):
        db.close()
    with pytest.raises(AttributeError):
        db.abort()
    with pytest.raises(TypeError):
        with db:
            pass
    db.execute('SELECT 1').close()
    server.release_databases()


def test_open_never_gives_the_host_object(server):
    shared = server.asqueel_dbs['default']
    host_db = server.db
    with shared.open() as opened:
        assert opened is not host_db
        assert server.db is host_db
    server.release_databases()


def test_open_before_the_first_read_does_not_become_the_host_object(server):
    shared = server.asqueel_dbs['default']
    opened = shared.open(user='script')
    opened.table('app.item').insert({'id': 3, 'owner': 'script'})
    host_db = server.db
    assert host_db is not opened
    assert 'user' not in host_db.currentEnv
    opened.commit()
    opened.close()
    assert server.db is host_db
    assert [row['id'] for row in host_db.table('app.item').query(columns='$id').fetch()] == [3]
    server.release_databases()


def test_temp_env_connection_name_selects_the_named_session(server):
    main = server.db
    with main.tempEnv(connectionName='alfa'):
        main.table('app.item').insert({'id': 2, 'owner': 'alfa'})
    main.rollback()
    with main.tempEnv(connectionName='alfa'):
        assert main.currentConnectionName == 'alfa'
        main.commit()
    assert [row['id'] for row in main.table('app.item').query(columns='$id').fetch()] == [2]
    server.release_databases()


def test_the_channel_ends_with_the_host_object(server):
    main = server.db
    with main.tempEnv(connectionName='alfa'):
        main.table('app.item').insert({'id': 4, 'owner': 'alfa'})
    server.release_databases()
    fresh = server.db
    assert fresh.table('app.item').query(columns='$id').fetch() == []
    with fresh.tempEnv(connectionName='alfa'):
        assert fresh.table('app.item').query(columns='$id').fetch() == []
    server.release_databases()


def test_the_shared_database_is_an_asqueeldb_and_not_a_session(server):
    shared = server.asqueel_dbs['default']
    assert isinstance(shared, AsqueelDb)
    assert not isinstance(shared, ContextDb)
