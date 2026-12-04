"""asqueel#56: AsqueelDb shared by every call, ContextDb per call."""
import contextvars
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from asqueel import AsqueelDb, ContextDb, SqlDatabaseConfig, TransactionStateError
from tests.package_layout_support import write_layout


def declare(root):
    note = root.packages().package('app', sqlschema='main', sqlprefix=False).table('note', pkey='id')
    note.column('id', dtype='L')
    note.column('text')


@pytest.fixture
def db(tmp_path):
    source = SqlDatabaseConfig()
    root = source.source.db('runtime', implementation='sqlite')
    root.connection('main', database=str(tmp_path / 'runtime.sqlite'))
    # The channel 'alfa' of tempEnv(connectionName='alfa') connects to the same file.
    root.connection('alfa', database=str(tmp_path / 'runtime.sqlite'))
    declare(root)
    shared = AsqueelDb(source)
    session = shared.open()
    try:
        session.migrate()
        session.commit()
    finally:
        session.close()
    yield shared
    shared.close()


@pytest.fixture
def memory_db():
    source = SqlDatabaseConfig()
    source.source.db('memory', implementation='sqlite', conninfo=':memory:')
    shared = AsqueelDb(source)
    yield shared
    shared.close()


def texts(session):
    return [row['text'] for row in session.table('app.note').query(columns='$text', order_by='$id').fetch()]


def test_the_shared_database_holds_no_connection(db):
    with pytest.raises(TransactionStateError):
        db.execute('SELECT 1')
    with pytest.raises(TransactionStateError):
        db.commit()
    with pytest.raises(TransactionStateError):
        db.rollback()
    with pytest.raises(TransactionStateError):
        db.table('app.note').insert({'id': 1, 'text': 'x'})


def test_the_main_session_is_one_per_call(db):
    # The host mechanism: _session() reuses the ContextDb of the current call.
    session = db._session()
    assert isinstance(session, ContextDb)
    assert isinstance(session, AsqueelDb)
    assert db._session() is session
    assert session.model is db.model
    session._close(warn=True)


def test_open_gives_a_new_object_each_time(db):
    first = db.open()
    second = db.open()
    assert isinstance(first, ContextDb)
    assert first is not second
    assert first.model is second.model is db.model
    first.close()
    second.close()


def test_a_channel_is_independent_and_reused(db):
    main = db.open()
    with main.tempEnv(connectionName='alfa'):
        main.table('app.note').insert({'id': 1, 'text': 'from alfa'})
        assert main.currentConnectionName == 'alfa'
    assert main.currentConnectionName == '_main_connection'
    assert texts(main) == []
    main.rollback()
    with main.tempEnv(connectionName='alfa'):
        assert texts(main) == ['from alfa']
        main.commit()
    assert texts(main) == ['from alfa']
    main.close()


def test_tables_are_bound_to_their_session(db):
    main = db.open()
    other = db.open()
    table = main.table('app.note')
    assert main.table('app.note') is table
    assert other.table('app.note') is not table
    assert table.model is db.table('app.note').model
    assert table.db is main
    assert main.tables['app.note'] is table
    assert other.tables['app.note'] is other.table('app.note')
    other.close()
    main.close()


def test_a_closed_session_refuses_any_use(db):
    beta = db.open()
    try:
        beta.execute('SELECT 1').close()
    finally:
        beta.close()
    with pytest.raises(TransactionStateError):
        beta.execute('SELECT 1')
    with pytest.raises(TransactionStateError):
        beta.table('app.note')


def test_a_new_main_session_follows_a_closed_one(db):
    first = db.open()
    first.close()
    second = db.open()
    assert second is not first
    second.close()


def test_closing_the_database_with_pending_work_rolls_back_and_warns(db, caplog):
    pending = db.open()
    pending.table('app.note').insert({'id': 1, 'text': 'lost'})
    with caplog.at_level(logging.WARNING):
        db.close()
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert 'runtime' in warnings[0] and 'closed with uncommitted work' in warnings[0]
    with pytest.raises(TransactionStateError):
        pending.table('app.note')
    main = db.open()
    try:
        assert texts(main) == []
    finally:
        main.close()


def test_close_closes_the_open_cursors_without_error(db):
    session = db.open()
    cursor = session.execute('SELECT id FROM note')
    session.close()
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.fetchall()


def test_close_connection_keeps_the_legacy_meaning(db):
    session = db.open()
    session.table('app.note').insert({'id': 1, 'text': 'rolled back'})
    session.closeConnection()
    assert texts(session) == []
    session.table('app.note').insert({'id': 2, 'text': 'kept'})
    session.commit()
    assert texts(session) == ['kept']
    session.close()


def test_one_call_from_two_threads_in_sequence_shares_one_transaction(db):
    call = contextvars.copy_context()
    # The host mechanism: _session() finds the call through the ContextVar.
    session = call.run(db._session)
    session.table('app.note').insert({'id': 1, 'text': 'first thread'})

    def second_thread():
        same = db._session()
        same.table('app.note').insert({'id': 2, 'text': 'second thread'})
        return same, texts(same)

    with ThreadPoolExecutor(max_workers=1) as pool:
        same, seen = pool.submit(call.run, second_thread).result()
    assert same is session
    assert seen == ['first thread', 'second thread']
    session.commit()
    session._close(warn=True)
    main = db.open()
    try:
        assert texts(main) == ['first thread', 'second thread']
    finally:
        main.close()


def test_two_calls_on_one_thread_see_two_sessions(db):
    first = contextvars.Context().run(db._session)
    second = contextvars.Context().run(db._session)
    assert first is not second
    first._close(warn=True)
    second._close(warn=True)


def test_memory_database_keeps_its_data_across_sessions(memory_db):
    first = memory_db.open()
    try:
        first.execute('CREATE TABLE item (id INTEGER)').close()
        first.execute('INSERT INTO item VALUES (1)').close()
        first.commit()
    finally:
        first.close()
    second = memory_db.open()
    try:
        assert [row['id'] for row in second.execute('SELECT id FROM item').fetchall()] == [1]
    finally:
        second.close()


def test_memory_database_refuses_a_second_open_session(memory_db):
    first = memory_db.open()
    try:
        with pytest.raises(TransactionStateError):
            memory_db.open()
    finally:
        first.close()


def test_closing_the_memory_database_closes_its_open_session(memory_db):
    session = memory_db.open()
    session.execute('SELECT 1').close()
    memory_db.close()
    with pytest.raises(TransactionStateError):
        session.execute('SELECT 1')


def test_each_session_has_an_adapter_bound_to_it(db):
    main = db.open()
    other = db.open()
    assert main.adapter.dbroot is main
    assert other.adapter.dbroot is other
    main.setConstraintsDeferred()
    other.close()
    # The deferred constraints are transaction state: abort() ends it.
    main.abort()


def test_the_hierarchical_handler_belongs_to_the_session_table(tmp_path):
    source = SqlDatabaseConfig()
    root = source.source.db('tree', implementation='sqlite')
    root.connection('main', database=str(tmp_path / 'tree.sqlite'))
    table = root.packages().package('app', sqlschema='main', sqlprefix=False).table('category')
    table.options().sysFields()
    table.options().hierarchical('code')
    table.column('code')
    shared = AsqueelDb(source)
    session = shared.open()
    try:
        session.migrate()
        session.commit()
    finally:
        session.close()
    alfa = shared.open()
    category = alfa.table('app.category')
    assert category.hierarchicalHandler.tblobj is category
    category.insert({'code': 'a'})
    alfa.commit()
    alfa.close()
    main = shared.open()
    try:
        assert [row['code'] for row in main.table('app.category').query(columns='$code').fetch()] == ['a']
    finally:
        main.close()
    shared.close()


NOTE = '''
class Table:
    def config_db(self, pkg):
        note = pkg.table('note', pkey='id')
        note.column('id', dtype='L')
        note.column('text')
        note.formulaColumn('session_name', sql_formula=True, dtype='T')
        note.formulaColumn('owner', sql_formula="#ENV(owner_name)", dtype='T')
        note.formulaColumn('counted', select='count_notes', dtype='L')

    def sql_formula_session_name(self, attr):
        SEEN.append(('formula', self.db))
        count = self.db.execute('SELECT count(*) AS n FROM note').fetchone()['n']
        return f"'{self.db.currentConnectionName}:{count}'"

    def env_owner_name(self):
        SEEN.append(('env', self.db))
        return "'" + self.db.currentConnectionName + "'"

    def subquery_count_notes(self):
        SEEN.append(('subquery', self.db))
        return dict(table='app.note', columns='count(*)', where='$id=#THIS.id')

    def formulaColumn_scaled(self):
        return dict(name='scaled', sql_formula=f"$id * {self.db.currentEnv.get('factor', 1)}", dtype='L')
'''


@pytest.fixture
def layout_db(tmp_path):
    import builtins
    builtins.SEEN = []
    path = write_layout(tmp_path / 'app', note=NOTE)
    source = SqlDatabaseConfig()
    root = source.source.db('layout', implementation='sqlite')
    root.connection('main', database=str(tmp_path / 'layout.sqlite'))
    root.packages().package('app', sqlschema='main', sqlprefix=False, path=path)
    shared = AsqueelDb(source)
    session = shared.open()
    try:
        session.migrate()
        session.table('app.note').insert({'id': 1, 'text': 'one'})
        session.commit()
    finally:
        session.close()
    yield shared, builtins.SEEN
    shared.close()
    del builtins.SEEN


def test_table_methods_called_by_the_compiler_run_on_the_session_table(layout_db):
    # wf:contract: a sql_formula_<name>, env_<name> or subquery_<name> method of a package
    # wf:contract: Table class, reached while a ContextDb compiles a query, is called on the
    # wf:contract: table of that ContextDb: inside the method self.db is that ContextDb, and a
    # wf:contract: query the method runs executes on its connection.
    shared, seen = layout_db
    alfa = shared.open()
    alfa.table('app.note').insert({'id': 2, 'text': 'two'})
    rows = alfa.table('app.note').query(columns='$session_name,$owner,$counted', order_by='$id').fetch()
    assert [row['session_name'] for row in rows] == ['_main_connection:2', '_main_connection:2']
    assert [row['owner'] for row in rows] == ['_main_connection', '_main_connection']
    assert [row['counted'] for row in rows] == [1, 1]
    assert {kind for kind, _ in seen} == {'formula', 'env', 'subquery'}
    assert all(db is alfa for _, db in seen)
    alfa.abort()


def test_formula_column_methods_are_cached_in_the_session_environment(layout_db):
    # wf:contract: the formulaColumn_<name>() columns of a table are cached in currentEnv of
    # wf:contract: the ContextDb that compiles the query, not of the shared AsqueelDb: two
    # wf:contract: sessions with different environments each get the columns of their own env.
    shared, _ = layout_db
    double = shared.open(factor=2)
    try:
        assert [row['scaled'] for row in double.table('app.note').query(columns='$scaled').fetch()] == [2]
        assert '_virtual_columns_app_note' in double.currentEnv
    finally:
        double.close()
    triple = shared.open(factor=3)
    try:
        assert [row['scaled'] for row in triple.table('app.note').query(columns='$scaled').fetch()] == [3]
    finally:
        triple.close()
    assert '_virtual_columns_app_note' not in shared.currentEnv


def test_concurrent_use_of_one_session_is_refused(db):
    # wf:contract: while one thread is inside session.execute, a second thread calling
    # wf:contract: session.execute on the same ContextDb raises TransactionStateError at once
    # wf:contract: (the executing flag); the first statement completes normally.
    session = db.open()
    session.execute('SELECT 1').close()
    started = threading.Event()

    def slow():
        started.set()
        time.sleep(0.3)
        return 1

    session._connections['_main_connection']['connection'].create_function('slow', 0, slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(lambda: session.execute('SELECT slow() AS v').fetchall())
        started.wait()
        with pytest.raises(TransactionStateError):
            session.execute('SELECT 1')
        assert [row['v'] for row in first.result()] == [1]
    session.close()
