"""Option-defined field order is shared by the runtime and migration renderers."""
import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig


def recipe(dsn, *, features=(), before=False, custom=False, initial=False):
    cfg = SqlDatabaseConfig()
    root = cfg.source.db('test', implementation='postgres', conninfo=dsn)
    if 'embedding' in features:
        root.options().embeddingProfile('text', model='demo', dimensions=3)
    table = root.packages().package('app', sqlschema='app', sqlprefix=False).table('doc', pkey='id')

    def options():
        table.options().counter(field='position')
        if 'embedding' in features:
            table.options().embedding('body')
        if 'fullText' in features:
            table.options().fullText('body', language='simple')

    if before:
        options()
    table.column('id', dtype='L')
    if custom:
        table.column('body_emb', dtype='VEC', size='3', name_long='My embedding')
        table.column('body_hash', dtype='T', name_long='Fingerprint')
    if not initial:
        table.column('body', dtype='T', sqlname='content')
        table.column('title', dtype='T')
    if not before:
        options()
    return cfg


@pytest.mark.parametrize('before', [True, False])
@pytest.mark.parametrize('custom', [True, False])
def test_field_positions_survive_composition_and_rendering(before, custom):
    cfg = recipe('dbname=unused', features=('embedding', 'fullText'), before=before, custom=custom)
    original = cfg.source.to_json()
    expected = ['position', 'id', 'body', 'title', 'body_tsv', 'body_hash', 'body_emb', 'body_emb_hash']
    for _ in range(2):
        db = AsqueelDb(cfg)
        try:
            doc = db.model.table('app.doc')
            assert list(doc.columns) == expected
            if custom:
                assert doc.column('body_emb').attributes['name_long'] == 'My embedding'
                assert doc.column('body_hash').attributes['name_long'] == 'Fingerprint'
            structure = db.config.builder.render(mode='migration')
            columns = structure['root']['schemas']['app']['tables']['doc']['columns']
            assert list(columns) == ['content' if name == 'body' else name for name in expected]
            assert cfg.source.to_json() == original
        finally:
            db.close()


@pytest.mark.postgresql
@pytest.mark.parametrize('features', [('embedding',), ('fullText',), ('embedding', 'fullText')])
def test_add_source_and_generated_columns_in_one_migration(pg_database, pg_params, features):
    dsn = make_conninfo(dbname=pg_database.get_dbname(), **pg_params)
    with psycopg.connect(dsn, autocommit=True) as conn:
        if 'embedding' in features and not conn.execute(
                "SELECT 1 FROM pg_available_extensions WHERE name='vector'").fetchone():
            pytest.skip('pgvector unavailable')
        initial = AsqueelDb(recipe(dsn, initial=True))
        try:
            initial.migrate()
            conn.execute('INSERT INTO app.doc(id) VALUES (1)')
        finally:
            initial.close()
        db = AsqueelDb(recipe(dsn, features=features, before=True))
        try:
            plan = db.migration_plan()
            ddl = plan['sql']
            source = ddl.index('ADD COLUMN "content"')
            if 'embedding' in features:
                assert source < ddl.index('ADD COLUMN "body_hash"')
            if 'fullText' in features:
                assert source < ddl.index('ADD COLUMN "body_tsv"')
            assert db.migrate(expected_plan=plan)['verified']
            assert db.migrate()['empty']
            for text in ('first value', 'updated value'):
                conn.execute('UPDATE app.doc SET content = %s WHERE id = 1', (text,))
                if 'embedding' in features:
                    assert conn.execute('SELECT body_hash = md5(content) FROM app.doc').fetchone() == (True,)
                if 'fullText' in features:
                    assert conn.execute(
                        "SELECT body_tsv = to_tsvector('simple', content) FROM app.doc").fetchone() == (True,)
        finally:
            db.close()
