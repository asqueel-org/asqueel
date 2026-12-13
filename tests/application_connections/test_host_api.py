"""An explicit host owns one database context per registered call."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import pytest

from asqueel import TransactionStateError
from tests.application_connections.test_session_boundaries import note_db, ids


@pytest.fixture
def database(tmp_path):
    shared = note_db(str(tmp_path / 'host.sqlite'), aux=str(tmp_path / 'host.sqlite'))
    try:
        yield shared
    finally:
        shared.close()


def test_explicit_child_keeps_ambient_parent(database):
    parent = database._session()
    child = database.open_call()
    assert child is not parent
    assert database._session() is parent
    database.release_call(child)
    assert parent.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(TransactionStateError):
        child.execute("SELECT 1")


def test_channel_rollback_and_committed_data(database, caplog):
    main = database.open_call()
    main.table("app.note").insert({"id": "keep", "text": "committed"})
    main.commit()
    with main.tempEnv(connectionName="aux"):
        main.table("app.note").insert({"id": "discard", "text": "pending"})
    database.release_call(main)
    database.release_call(main)
    assert "rolled back" in caplog.text
    check = database.open_call()
    assert ids(check) == ["keep"]
    database.release_call(check)


def test_lifecycle_is_host_only(database):
    main = database.open_call()
    assert not hasattr(main, "open_call")
    assert not hasattr(main, "release_call")
    standalone = database.open()
    with pytest.raises(ValueError):
        database.release_call(standalone)
    standalone.close()
    database.release_call(main)


def test_release_cannot_cross_databases(database, tmp_path):
    other = note_db(str(tmp_path / "other.sqlite"))
    try:
        main = database.open_call()
        with pytest.raises(ValueError):
            other.release_call(main)
        assert ids(main) == []
        database.release_call(main)
    finally:
        other.close()


def test_worker_first_acquisition_and_release_from_another_context(database):
    with ThreadPoolExecutor(max_workers=1) as pool:
        main = pool.submit(copy_context().run, database.open_call).result()
        assert ids(main) == []
        pool.submit(copy_context().run, database.release_call, main).result()
        with pytest.raises(TransactionStateError):
            main.execute("SELECT 1")
