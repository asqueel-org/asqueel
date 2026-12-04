"""Connection lifecycle: open() with close(), abort() and the with, no acquire/outcome, deferred calls in currentEnv (Macro 6, Phase 1)."""
import pytest

import asqueel
from asqueel import AsqueelDb, ContextDb, TransactionStateError
from tests.option_tables_support import IMPLEMENTATIONS, migrated_db

DEFER_KEY = 'to_commit_defer_calls__main_db__main_connection'
AFTER_KEY = 'after_commit_defer_calls__main_db__main_connection'


def declare(pkg):
    note = pkg.table('note', pkey='id')
    note.column('id', size=':22')
    note.column('text')


@pytest.fixture(params=IMPLEMENTATIONS)
def db(request, tmp_path):
    with migrated_db(request.param, tmp_path, declare) as db:
        yield db


def count(db):
    return db.table('app.note').query(columns='$id').count()


def test_the_connection_api_has_no_acquire_or_outcome_and_close_only_on_open(db):
    for name in ('acquire', 'outcome', '__enter__', '__exit__'):
        assert not hasattr(AsqueelDb, name), name
        assert not hasattr(ContextDb, name), name
    assert not hasattr(ContextDb, 'close')
    assert not hasattr(ContextDb, 'abort')
    for name in ('close', 'abort', '__enter__', '__exit__'):
        assert hasattr(db, name), name
    assert not hasattr(asqueel, 'session')
    assert not hasattr(asqueel, 'SessionDb')
    assert not hasattr(asqueel, 'DatabaseClosedError')


def test_open_clears_the_environment_and_applies_the_initial_values(db):
    db.updateEnv(user='old', tenant='t1')
    db.close()
    with db.shared.open(user='ada') as opened:
        assert opened is not db and opened.shared is db.shared
        assert opened.currentEnv == {'user': 'ada'}
    with db.shared.open() as opened:
        assert opened.currentEnv == {}


def test_abort_closes_the_connection_and_drops_uncommitted_work(db):
    db.close()
    opened = db.shared.open()
    opened.table('app.note').insert({'id': 'kept', 'text': 'a'})
    opened.commit()
    opened.table('app.note').insert({'id': 'lost', 'text': 'b'})
    opened.abort()
    with db.shared.open() as opened:
        assert opened.table('app.note').query(columns='$id').fetchPkeys() == ['kept']


def test_close_with_uncommitted_work_raises_and_changes_nothing(db):
    db.close()
    opened = db.shared.open()
    opened.table('app.note').insert({'id': 'n1', 'text': 'a'})
    with pytest.raises(TransactionStateError, match='not committed'):
        opened.close()
    assert count(opened) == 1
    opened.commit()
    opened.close()
    with db.shared.open() as opened:
        assert count(opened) == 1


def test_close_with_work_pending_only_on_a_channel_raises(db):
    db.close()
    opened = db.shared.open()
    # The channel 'main' is a second connection on the configured connection 'main'.
    with opened.tempEnv(connectionName='main'):
        opened.table('app.note').insert({'id': 'n1', 'text': 'a'})
    with pytest.raises(TransactionStateError, match='not committed'):
        opened.close()
    with opened.tempEnv(connectionName='main'):
        opened.commit()
    opened.close()
    with db.shared.open() as opened:
        assert count(opened) == 1


def test_close_with_a_deferred_call_pending_raises(db):
    db.close()
    opened = db.shared.open()
    opened.deferToCommit(lambda: None)
    with pytest.raises(TransactionStateError, match='not committed'):
        opened.close()
    opened.abort()


def test_with_exit_by_exception_aborts_and_the_exception_continues(db):
    db.close()
    with pytest.raises(RuntimeError, match='boom'):
        with db.shared.open() as opened:
            opened.table('app.note').insert({'id': 'lost', 'text': 'b'})
            raise RuntimeError('boom')
    with pytest.raises(TransactionStateError):
        count(opened)
    with db.shared.open() as opened:
        assert count(opened) == 0


def test_with_normal_exit_raises_on_uncommitted_work(db):
    db.close()
    with pytest.raises(TransactionStateError, match='not committed'):
        with db.shared.open() as opened:
            opened.table('app.note').insert({'id': 'n1', 'text': 'a'})
    opened.abort()


def test_with_after_a_manual_close_or_abort_does_nothing(db):
    db.close()
    with db.shared.open() as opened:
        opened.table('app.note').insert({'id': 'n1', 'text': 'a'})
        opened.commit()
        opened.close()
    with db.shared.open() as opened:
        opened.table('app.note').insert({'id': 'n2', 'text': 'b'})
        opened.abort()
    with db.shared.open() as opened:
        assert opened.table('app.note').query(columns='$id').fetchPkeys() == ['n1']


def test_any_use_after_close_or_abort_raises(db):
    db.close()
    for end in ('close', 'abort'):
        opened = db.shared.open()
        getattr(opened, end)()
        with pytest.raises(TransactionStateError):
            opened.table('app.note')
        with pytest.raises(TransactionStateError):
            opened.commit()
        with pytest.raises(TransactionStateError):
            opened.close()
        with pytest.raises(TransactionStateError):
            opened.abort()


def test_open_never_reuses_an_open_object(db):
    first = db.shared.open()
    second = db.shared.open(user='other')
    try:
        assert first is not second and first is not db and second is not db
        first.table('app.note').insert({'id': 'n1', 'text': 'a'})
        assert second.currentEnv == {'user': 'other'}
        first.commit()
        assert count(second) == 1
    finally:
        first.close()
        second.close()


def test_close_connection_rolls_back_and_the_database_stays_usable(db):
    db.table('app.note').insert({'id': 'lost', 'text': 'b'})
    db.closeConnection()
    assert count(db) == 0
    db.table('app.note').insert({'id': 'kept', 'text': 'a'})
    db.commit()
    assert count(db) == 1


def test_deferred_calls_live_in_currentEnv_per_connection_key(db):
    calls = []
    db.deferToCommit(calls.append, 'before')
    db.deferAfterCommit(calls.append, 'after')
    assert DEFER_KEY in db.currentEnv
    assert AFTER_KEY in db.currentEnv
    db.table('app.note').insert({'id': 'n1', 'text': 'a'})
    db.commit()
    assert calls == ['before', 'after']


def test_clearCurrentEnv_drops_the_pending_deferred_calls(db):
    calls = []
    db.table('app.note').insert({'id': 'n1', 'text': 'a'})
    db.deferToCommit(calls.append, 'before')
    db.clearCurrentEnv()
    db.commit()
    assert calls == []
    assert count(db) == 1


def test_defer_to_commit_with_the_same_id_returns_the_kwargs_to_accumulate(db):
    seen = []

    def collect(items=None):
        seen.append(list(items))

    first = db.deferToCommit(collect, items=['a'], _deferredId='one')
    second = db.deferToCommit(collect, items=['b'], _deferredId='one')
    assert second is first
    second['items'].append('b')
    db.table('app.note').insert({'id': 'n1', 'text': 'a'})
    db.commit()
    assert seen == [['a', 'b']]
