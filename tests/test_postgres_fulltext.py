"""Exercise both options through the public builder, migrations and SQL queries."""
import pytest
from psycopg.conninfo import make_conninfo

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError
from asqueel.errors import MigrationError


def recipe(dsn, *, catalog='_asql_.document', mode='document', backend='postgres',
           active=True, language='italian', encrypted=False, body_language=None, body=True, text_parent='issue_id'):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation=backend, conninfo=dsn)
    if catalog:
        root.options().fullTextCatalog(table=catalog, language=language)
    app = root.packages().package('app', sqlschema='app', sqlprefix=False)
    issue = app.table('issue', pkey='id')
    issue.column('id', dtype='L')
    issue.column('title', dtype='A', size=':80')
    issue.column('body', dtype='T', encrypted='R' if encrypted else None)
    issue.column('draft', dtype='B')
    issue.column('removed', dtype='DHZ')
    issue.column('tenant', dtype='L')
    issue.attr.update(draftField='draft', logicalDeletionField='removed', partition_tenant='company')
    if active:
        issue.options().fullText('title')
        if body:
            issue.options().fullText('body', mode=mode, name='{title}', language=body_language)
    other = root.packages().package('gh', sqlschema='gh', sqlprefix=False)
    attachment = other.table('attachment', pkey='id')
    attachment.column('id', dtype='L')
    attachment.column('issue_id', dtype='L').relation('app.issue.id', foreign_key=True, onDelete_sql='setnull')
    attachment.column('text', dtype='T')
    attachment.column('file', dtype='T')
    if active:
        attachment.options().fullText('text', mode='document', maintable_pkey=text_parent)
        attachment.options().fullText('file', mode='document', maintable_pkey='issue_id',
                                      language='english', preprocess='ocr')
    return AsqueelDb(config)


@pytest.fixture
def dsn(pg_database, pg_params):
    return make_conninfo(dbname=pg_database.get_dbname(), **pg_params)


@pytest.fixture
def search(dsn):
    shared = recipe(dsn)
    try:
        assert 'CREATE TRIGGER' in shared.migration_plan()['sql']
        assert not shared.migrate()['empty']
        assert shared.migrate()['empty']
        with shared.open() as db:
            try:
                yield db, db.table('app.issue'), db.table('_asql_.document')
            finally:
                db.abort()
    finally:
        shared.close()


def test_invalid_declarations():
    with pytest.raises(UnsupportedFeatureError, match='PostgreSQL'):
        recipe(':memory:', backend='sqlite')
    with pytest.raises(ValueError, match='fullTextCatalog'):
        recipe('dbname=test', catalog=None)
    with pytest.raises(ValueError, match='unencrypted'):
        recipe('dbname=test', encrypted=True)
    with pytest.raises(ValueError, match='Invalid full-text'):
        recipe('dbname=test', language="it'); --")


@pytest.mark.postgresql
def test_search(search):
    db, issue, documents = search
    issue.insert(dict(id=1, title='Cercare', body='Molti documenti'))
    assert issue.tsQuery('cercare').fetch()[0]['rank'] > 0
    hit, = documents.tsQuery('documento', condition='$app_issue_id=:i', i=1).fetch()
    assert hit['name'] == 'Cercare' and '<mark>documenti</mark>' in hit['document_snippet']
    assert not documents.tsQuery('documento', language='english').fetch()
    assert not documents.tsQuery('$id').fetch()
    assert not documents.tsQuery("@nope' OR 1=1 --").fetch()
    hit, = issue.query(columns='$title_rank,$title_snippet',
                       where='#TSQUERY($title_tsv,:q,:lang)', q='cercare', lang='italian').fetch()
    assert hit['title_rank'] > 0 and '<mark>' in hit['title_snippet']
    hit, = issue.query(columns='#TSRANK_a([0.1,0.2,0.4,1],8) AS score,#TSHEADLINE_b($title) AS preview',
                       where='#TSQUERY_a($title_tsv,:q,:lang) AND #TSQUERY_b($title_tsv,:q,:lang)',
                       q='cercare', lang='italian').fetch()
    assert hit['score'] > 0 and '<mark>' in hit['preview']
    db.execute("UPDATE app.issue SET title='Altro'")
    assert documents.tsQuery('documento').fetch()[0]['name'] == 'Altro'
    db.execute("UPDATE app.issue SET body=NULL")
    assert not issue.tsQuery('cercare').fetch()
    assert not documents.query().fetch()


@pytest.mark.postgresql
def test_optional_parent(search):
    db, issue, documents = search
    for i in (7, 8):
        issue.insert(dict(id=i, title='Issue', body='testo'))
    db.table('gh.attachment').insert(dict(id=42, text='allegato', file='a.pdf'))
    for parent in (None, 7, 8, None, 7):
        db.execute('UPDATE gh.attachment SET issue_id=:pid', dict(pid=parent))
        rows = documents.query(columns='$app_issue_id', where='$gh_attachment_id=42').fetch()
        assert [r['app_issue_id'] for r in rows] == [parent, parent]
    db.execute('DELETE FROM app.issue WHERE id=7')
    db.commit()
    assert len(documents.query().fetch()) == 3
    assert documents.tsQuery('allegato', columns='$app_issue_id').fetch()[0]['app_issue_id'] is None
    db.execute('DELETE FROM gh.attachment')
    assert len(documents.query().fetch()) == 1


@pytest.mark.postgresql
def test_extraction(search):
    db, issue, documents = search
    issue.insert(dict(id=7))
    db.table('gh.attachment').insert(dict(id=42, file='a.pdf'))
    db.execute("UPDATE _asql_.document SET document_text='searches', extraction_ts=now()")
    db.execute("UPDATE gh.attachment SET issue_id=7")
    assert documents.tsQuery('search', language='english').fetch()
    db.execute("UPDATE gh.attachment SET file='b.pdf'")
    assert not documents.tsQuery('search', language='english').fetch()
    row, = documents.query().fetch()
    assert row['extraction_ts'] is None and row['document_text'] is None


@pytest.mark.postgresql
def test_source_visibility(search):
    db, issue, documents = search
    issue.insert(dict(id=7, body='testo', draft=True, tenant=1))
    db.table('gh.attachment').insert(dict(id=42, issue_id=7, text='testo'))
    assert not documents.tsQuery('testo').fetch()
    assert len(documents.tsQuery('testo', exclude_draft=False).fetch()) == 2
    db.execute("UPDATE app.issue SET draft=false, removed=now()")
    assert not documents.tsQuery('testo').fetch()
    db.execute("UPDATE app.issue SET removed=NULL")
    db.updateEnv(current_company=2)
    assert not documents.tsQuery('testo').fetch()
    db.updateEnv(current_company=1)
    assert len(documents.tsQuery('testo').fetch()) == 2


@pytest.mark.postgresql
def test_backfill(dsn):
    initial = recipe(dsn, catalog=None, active=False)
    initial.migrate()
    with initial.open() as db:
        db.table('app.issue').insert(dict(id=1, title='Esempio', body='documento'))
        db.commit()
    initial.close()
    shared = recipe(dsn, catalog='ltx.document')
    shared.migrate()
    with shared.open() as db:
        assert db.table('app.issue').tsQuery('esempio').fetch()
        assert db.table('ltx.document').tsQuery('documento').fetch()
    assert shared.migration_plan()['empty']
    shared.close()


@pytest.mark.postgresql
def test_atomic_backfill_failure(dsn):
    initial = recipe(dsn, catalog=None, active=False)
    initial.migrate()
    with initial.open() as db:
        db.table('app.issue').insert(dict(id=1, title='Esempio', body='documento'))
        db.commit()
    broken = recipe(dsn, body_language='no_such_configuration')
    with pytest.raises(MigrationError, match='no_such_configuration'):
        broken.migrate()
    with initial.open() as db:
        assert db.execute("SELECT to_regclass('_asql_.document')").fetchone()[0] is None
        assert db.table('app.issue').query().fetch()[0]['body'] == 'documento'
    initial.close()
    broken.close()


@pytest.mark.postgresql
def test_reconfigure(dsn):
    initial = recipe(dsn)
    initial.migrate()
    with initial.open() as db:
        db.table('app.issue').insert(dict(id=1, body='searches'))
        db.commit()
    initial.close()
    revised = recipe(dsn, body_language='english')
    plan = revised.migration_plan()
    assert 'CREATE OR REPLACE FUNCTION' in plan['sql']
    assert 'CREATE TRIGGER' not in plan['sql']
    assert revised.migrate()['plan_id'] == plan['plan_id']
    assert revised.migration_plan()['empty']
    with revised.open() as db:
        docs = db.table('_asql_.document')
        assert len(docs.query().fetch()) == 1
        assert docs.tsQuery('search', language='english').fetch()
    revised.close()
    disabled = recipe(dsn, body=False)
    preview = disabled.migration_plan()
    assert 'DROP TRIGGER' not in preview['sql']
    assert any('still active' in warning for warning in preview['warnings'])
    assert 'DROP TRIGGER' in disabled.migration_plan(allow_removals=True)['sql']
    disabled.migrate(allow_removals=True)
    with disabled.open() as db:
        db.table('app.issue').insert(dict(id=2, body='another'))
        assert not db.table('_asql_.document').query().fetch()
        assert db.execute('SELECT count(*) FROM _asql_.document').fetchone()[0] == 1
        db.execute('UPDATE app.issue SET body=NULL WHERE id=1')
        db.commit()
    disabled.close()
    restored = recipe(dsn, body_language='english')
    restored.migrate()
    with restored.open() as db:
        doc, = db.table('_asql_.document').query().fetch()
        assert doc['app_issue_id'] == 2
    restored.close()


@pytest.mark.postgresql
def test_local_only(dsn):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation='postgres', conninfo=dsn)
    pkg = root.packages().package('app', sqlschema='app', sqlprefix=False)
    issue = pkg.table('issue', pkey='id')
    issue.column('id', dtype='serial')
    for field in ('title', 'body'):
        issue.column(field, dtype='T')
        issue.options().fullText(field, language='english')
    shared = AsqueelDb(config)
    assert 'CREATE TRIGGER' not in shared.migration_plan()['sql']
    shared.migrate()
    assert shared.migration_plan()['empty']
    with shared.open() as db:
        table = db.table('app.issue')
        table.insert(dict(title='Searches', body='Nothing'))
        with pytest.raises(ValueError, match='field'):
            table.tsQuery('search')
        assert table.tsQuery('search', field='title', columns=['$id', '$title']).fetch()
        assert not table.tsQuery('search', field='body', rank=False, snippet=False).fetch()
        assert db.execute("SELECT COUNT(*) FROM pg_indexes WHERE schemaname='app' "
                          "AND indexdef LIKE '%USING gin%'").fetchone()[0] == 2
        db.abort()
    shared.close()


@pytest.mark.postgresql
def test_export_runs_in_migration_without_asqueel(dsn):
    import json

    from asqueel_migration import apply_migration, database_for, plan_migration
    from psycopg.conninfo import conninfo_to_dict

    shared = recipe(dsn)
    structure = shared.config.builder.render(mode='migration')
    shared.close()
    schemas = structure['root']['schemas']
    assert len(schemas['_asql_']['functions']) == 3
    assert len(schemas['gh']['tables']['attachment']['triggers']) == 1
    db = database_for('postgres', conninfo_to_dict(dsn), application_schemas=list(schemas))
    try:
        text = json.dumps(structure)
        plan = plan_migration(db, text)
        result = apply_migration(db, text, expected_plan=plan['plan_id'])
        assert result['verified'] and result['remaining']['empty']
        with db.adapter.connect() as conn:
            conn.execute("INSERT INTO app.issue (id, body) VALUES (9, 'documenti')")
            assert conn.execute("SELECT app_issue_id FROM _asql_.document WHERE "
                                "document_tsv @@ to_tsquery('italian', 'documento')").fetchone() == (9,)
    finally:
        db.closeConnection()


@pytest.mark.postgresql
def test_retiring_one_parent_link_does_not_affect_other_fields(dsn):
    initial = recipe(dsn)
    initial.migrate()
    with initial.open() as db:
        db.table('app.issue').insert(dict(id=7, draft=True))
        db.table('gh.attachment').insert(dict(id=42, issue_id=7, text='allegato', file='a.pdf'))
        db.commit()
    initial.close()
    revised = recipe(dsn, text_parent=None)
    revised.migrate()
    with revised.open() as db:
        docs = db.table('_asql_.document')
        rows = docs.query(columns='$source_column,$app_issue_id', exclude_draft=False).fetch()
        assert {r['source_column']: r['app_issue_id'] for r in rows} == {'text': None, 'file': 7}
        assert len(docs.tsQuery('allegato').fetch()) == 1
    assert revised.migration_plan()['empty']
    revised.close()
