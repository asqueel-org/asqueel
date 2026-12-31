"""The configuration ``migration_engine`` goes to ``asqueel_migration.database_for``."""
import pytest

import asqueel.migration as migration
from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel_migration.exceptions import SqlMigrationError


def config(path, engine=None):
    options = {} if engine is None else {'migration_engine': engine}

    class Config(SqlDatabaseConfig):
        def main(self, root):
            columns = root.db(implementation='sqlite', conninfo=str(path), **options).packages().package(
                'app', sqlschema='main', sqlprefix=False).tables().table('items', pkey='id').columns()
            columns.column('id', dtype='L')
            columns.column('label', dtype='T')
    return Config


@pytest.fixture
def selections(monkeypatch):
    seen = []
    original = migration.database_for

    def database_for(*args, **kwargs):
        seen.append(kwargs.get('engine'))
        return original(*args, **kwargs)

    monkeypatch.setattr(migration, 'database_for', database_for)
    return seen


def test_default_requires_the_rust_engine(tmp_path, selections):
    runtime = AsqueelDb(config(tmp_path / 'default.db'))
    try:
        assert not runtime.migration_plan()['empty']
    finally:
        runtime.closeConnection()
    assert selections == ['rust']


def test_rust_engine_from_the_configuration(tmp_path, selections):
    pytest.importorskip('asqueel_migration_engine')
    path = tmp_path / 'rust.db'
    runtime = AsqueelDb(config(path, 'rust'))
    try:
        plan = runtime.migration_plan()
        assert 'CREATE TABLE' in plan['sql']
        result = runtime.migrate(expected_plan=plan)
        assert result['remaining']['empty']
        assert runtime.migration_plan()['empty']
    finally:
        runtime.closeConnection()
    assert selections == ['rust', 'rust', 'rust']


def test_unknown_engine_is_refused(tmp_path, selections):
    runtime = AsqueelDb(config(tmp_path / 'unknown.db', 'bogus'))
    try:
        with pytest.raises(SqlMigrationError, match="Unknown migration engine 'bogus'"):
            runtime.migration_plan()
    finally:
        runtime.closeConnection()
    assert selections == ['bogus']
