"""F1 contracts: named connections and legacy application environment."""
from datetime import date

import pytest

from asqueel import AsqueelDb, TransactionStateError
from asqueel.contracts import CompiledQuery
from tests.application_config.test_application import Recipe


def channel_driver(db, name):
    """The adapter of the channel ``name`` of ``db``: it rolls back and closes the channel connection."""
    return db._call_sessions[name].adapter


def test_named_transactions_commit_independently_and_reuse_connections():
    db = AsqueelDb(Recipe).open()
    # The adapter of db runs the statements of the main connection and of the channel 'other'.
    driver = db.adapter
    db.execute(CompiledQuery('main'))
    with db.tempEnv(connectionName='other'):
        db.execute(CompiledQuery('other'))
        db.commit()
    assert driver.persisted == ['other']
    with db.tempEnv(connectionName='other'):
        db.execute(CompiledQuery('other_again'))
        db.rollback()
        assert db.currentConnectionName == 'other'
    assert db.currentConnectionName == '_main_connection'
    db.rollback()
    assert driver.persisted == ['other']
    assert driver.calls.count('connect') == 2
    assert driver.calls.count('close') == 0
    db.closeConnection()
    assert driver.calls.count('close') == 1
    other_driver = channel_driver(db, 'other')
    assert other_driver.calls.count('close') == 0
    db.close()
    assert other_driver.calls.count('close') == 1


def test_sql_error_rolls_back_current_name_and_allows_retry():
    db = AsqueelDb(Recipe).open()
    driver = db.adapter
    db.execute(CompiledQuery('main'))
    with db.tempEnv(connectionName='other'):
        db.execute(CompiledQuery('discard'))
        with pytest.raises(LookupError):
            db.execute(CompiledQuery('fail'))
        db.execute(CompiledQuery('recovered'))
        db.commit()
    db.commit()
    assert driver.persisted == ['recovered', 'main']
    db.close()


def test_legacy_environment_scope_preserves_unrelated_changes():
    db = AsqueelDb(Recipe).open()
    db.currentEnv = {'user': 'original', 'options': []}
    original = db.currentEnv
    with pytest.raises(RuntimeError):
        with db.tempEnv(user='temporary', introduced=1):
            db.currentEnv['introduced'] = 2
            db.currentEnv['unrelated'] = 'keep'
            db.currentEnv['options'].append('keep')
            with db.tempEnv(user='nested'):
                assert db.currentEnv['user'] == 'nested'
            assert db.currentEnv['user'] == 'temporary'
            raise RuntimeError('scope')
    assert db.currentEnv is original
    assert db.currentEnv == {'user': 'original', 'options': ['keep'],
                             'introduced': 2, 'unrelated': 'keep'}
    snapshot = db.environment_snapshot()
    snapshot['options'].append('detached')
    assert db.currentEnv['options'] == ['keep']
    db.updateEnv(_excludeNoneValues=True, user=None, zero=0, flag=False)
    assert db.currentEnv['user'] == 'original'
    assert db.currentEnv['zero'] == 0 and db.currentEnv['flag'] is False
    db.clearCurrentEnv()
    assert db.currentEnv == {}
    assert db.workdate == date.today()
    db.workdate = date(2024, 1, 2)
    db.locale = 'it_IT'
    compiled = db.table('app.item').query(columns=':env_workdate AS day, :env_locale AS lang').compiled
    assert compiled.params == {'env_workdate': date(2024, 1, 2), 'env_locale': 'it_IT'}
    db.closeConnection()


def test_store_switch_is_explicitly_unsupported_not_silently_same_database():
    from asqueel import UnsupportedFeatureError
    db = AsqueelDb(Recipe).open()
    driver = db.adapter
    with db.tempEnv(storename='another_store'):
        with pytest.raises(UnsupportedFeatureError):
            db.execute(CompiledQuery('wrong_store'))
    assert not driver.calls
    db.closeConnection()


def test_closing_the_database_closes_every_session_after_one_failure():
    shared = AsqueelDb(Recipe)
    db = shared.open()
    driver = db.adapter
    db.execute(CompiledQuery('first'))
    with db.tempEnv(connectionName='other'):
        db.execute(CompiledQuery('second'))
    drivers = (driver, channel_driver(db, 'other'))
    for each in drivers:
        each.rollback_error = OSError('rollback failed')
    with pytest.raises(OSError):
        shared.close()
    for each in drivers:
        assert each.calls.count('rollback') == each.calls.count('close') == 1
    with pytest.raises(TransactionStateError):
        db.execute(CompiledQuery('closed'))
    with pytest.raises(TransactionStateError):
        with db.tempEnv(connectionName='other'):
            db.execute(CompiledQuery('closed'))


def test_repeated_commits_never_replay_prior_writes():
    db = AsqueelDb(Recipe).open()
    driver = db.adapter
    db.execute(CompiledQuery('first'))
    db.commit()
    db.commit()
    db.execute(CompiledQuery('second'))
    db.commit()
    assert driver.persisted == ['first', 'second']
    assert driver.calls.count('connect') == 1
    assert driver.calls.count('commit') == 2
    db.closeConnection()


def test_rollback_failure_preserves_sql_error_and_requires_explicit_recovery():
    from asqueel import TransactionStateError
    db = AsqueelDb(Recipe).open()
    driver = db.adapter
    driver.rollback_error = OSError('rollback failed')
    with pytest.raises(LookupError) as error:
        db.execute(CompiledQuery('fail'))
    assert isinstance(error.value.__cause__, OSError)
    assert driver.calls[-1] == 'close'
    with pytest.raises(TransactionStateError):
        db.execute(CompiledQuery('not yet'))
    driver.rollback_error = None
    db.rollback()
    db.execute(CompiledQuery('recovered'))
    db.commit()
    db.closeConnection()


def test_closing_the_database_releases_every_session_and_a_new_one_reopens():
    shared = AsqueelDb(Recipe)
    db = shared.open()
    driver = db.adapter
    db.execute(CompiledQuery('first'))
    with db.tempEnv(connectionName='other'):
        db.execute(CompiledQuery('second'))
    other_driver = channel_driver(db, 'other')
    shared.close()
    assert driver.persisted == []
    for each in (driver, other_driver):
        assert each.calls.count('rollback') == each.calls.count('close') == 1
    reopened = shared.open()
    assert reopened is not db
    reopened.execute(CompiledQuery('reopened'))
    reopened.commit()
    assert reopened.adapter.persisted == ['reopened']
    assert reopened.adapter.calls.count('connect') == 1
    reopened.close()


def test_default_workdate_binding_is_read_again_at_execution():
    db = AsqueelDb(Recipe).open()
    driver = db.adapter
    query = db.table('app.item').query(columns=':env_workdate AS day').compiled
    assert query.params['env_workdate'] == date.today()
    db.workdate = date(2000, 1, 1)
    db.execute(query)
    assert driver.executed_params[-1]['env_workdate'] == date(2000, 1, 1)
    db.rollback()
    db.closeConnection()


def test_direct_environment_assignment_shares_identity_like_legacy():
    db = AsqueelDb(Recipe).open()
    source = {'user': 'a'}
    db.currentEnv = source
    source['user'] = 'b'
    assert db.currentEnv is source
    assert db.currentEnv['user'] == 'b'
    with db.tempEnv(temporary=1):
        db.clearCurrentEnv()
        db.updateEnv(user='c')
    assert db.currentEnv == {'user': 'c'}
    db.closeConnection()
