"""Public embedding API, real PostgreSQL and deterministic stand-ins for API results."""
import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError


def recipe(dsn, *, version='1', backend='postgres', size=3, field='body', encrypted=False,
           active=True, explicit=False, profile='text', indexed=False):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation=backend, conninfo=dsn)
    table = root.packages().package('app', sqlschema='app', sqlprefix=False).table('doc', pkey='id')
    table.column('id', dtype='L')
    table.column('draft', dtype='B')
    table.attr.update(draftField='draft')
    table.column('body', dtype='T', encrypted='R' if encrypted else None)
    table.column('code', dtype='A', size=':80')
    if explicit:
        root.extensions().extension('vector')
    if active:
        opts = root.options()
        opts.embeddingProfile('text', model='demo', dimensions=size, version=version)
        opts.embeddingProfile('code', model='other', dimensions=2)
        if profile == 'text':
            table.options().embedding(field, indexed=indexed)
        else:
            table.options().embedding(field, emb_type=profile)
        table.options().embedding('code', emb_type='code')
        table.formulaColumn('similarity', sql_formula='#VECRANK', dtype='R')
        if not encrypted:
            table.options().fullText('body')
    return AsqueelDb(config)


def test_embedding_declarations():
    with pytest.raises(UnsupportedFeatureError, match='PostgreSQL'):
        recipe(':memory:', backend='sqlite')
    for kwargs in (dict(profile='unknown'), dict(size=16001), dict(field='id'), dict(encrypted=True)):
        with pytest.raises(ValueError):
            recipe('dbname=test', **kwargs)


def test_explicit_extension():
    recipe('dbname=test', explicit=True).close()


@pytest.fixture
def dsn(pg_database, pg_params):
    dsn = make_conninfo(dbname=pg_database.get_dbname(), **pg_params)
    with psycopg.connect(dsn) as conn:
        if not conn.execute("SELECT 1 FROM pg_available_extensions WHERE name='vector'").fetchone():
            pytest.skip('pgvector unavailable')
    return dsn


@pytest.mark.postgresql
def test_embeddings(dsn):
    shared = recipe(dsn)
    try:
        ddl = shared.migration_plan()['sql']
        assert 'vector(3)' in ddl and 'vector(2)' in ddl
        shared.migrate()
        assert shared.migrate()['empty']
        with shared.open() as db:
            doc = db.table('app.doc')
            doc.insert(dict(id=1, body='one', code='a'))
            doc.insert(dict(id=2, body='two'))
            doc.insert(dict(id=3, body=''))
            doc.insert(dict(id=4))
            assert len(doc.embeddingJobs('body', limit=1)) == 1
            first, second = doc.embeddingJobs('body')
            assert doc.embeddingJobs('body', after=first.pkey) == [second]
            assert doc.embeddingJobs('body', after=second.pkey) == []
            code, = doc.embeddingJobs('code')
            assert code.dimensions == 2 and code.model == 'other'
            assert doc.storeEmbedding(code, [1, 2])
            for bad in ([1], [1, 2, float('nan')], [0, 0, 0], [1e60, 0, 1], [1e-70, 0, 0]):
                with pytest.raises(ValueError):
                    doc.storeEmbedding(first, bad)
            assert doc.storeEmbedding(first, [1, 0, 0])
            assert not doc.storeEmbedding(first, [0, 1, 0])
            assert doc.storeEmbedding(second, [0, 1, 0])
            assert not doc.embeddingJobs('body')
            assert doc.tsQuery('one').fetch()
            hits = doc.vectorQuery('body', [1, 0, 0]).fetch()
            assert [r['body'] for r in hits] == ['one', 'two']
            assert hits[0]['distance'] == 0
            db.execute("UPDATE app.doc SET body='new' WHERE id=1").close()
            assert not doc.vectorQuery('body', [1, 0, 0], condition='$id=1').fetch()
            late, = doc.embeddingJobs('body')
            assert not doc.embeddingJobs('code')
            db.execute("UPDATE app.doc SET body=NULL WHERE id=1").close()
            assert not doc.storeEmbedding(late, [1, 0, 0])
            assert not doc.embeddingJobs('body')
            assert not doc.vectorQuery('body', [1, 0, 0], condition='$id=1').fetch()
            db.abort()
    finally:
        shared.close()


@pytest.mark.postgresql
def test_existing_rows_and_profile_change(dsn):
    initial = recipe(dsn, active=False)
    try:
        initial.migrate()
        with initial.open() as db:
            db.table('app.doc').insert(dict(id=1, body='before'))
            db.commit()
    finally:
        initial.close()
    shared = recipe(dsn)
    try:
        shared.migrate()
        with shared.open() as db:
            old, = db.table('app.doc').embeddingJobs('body')
            db.commit()
        with shared.open() as db:
            assert db.table('app.doc').storeEmbedding(old, [1, 0, 0])
            db.commit()
    finally:
        shared.close()
    changed = recipe(dsn, version='2')
    try:
        assert changed.migration_plan()['empty']
        with changed.open() as db:
            doc = db.table('app.doc')
            assert not doc.vectorQuery('body', [1, 0, 0]).fetch()
            assert not doc.storeEmbedding(old, [1, 0, 0])
            new, = doc.embeddingJobs('body')
            assert new.version == '2'
            assert doc.storeEmbedding(new, [0, 1, 0])
            assert doc.vectorQuery('body', [0, 1, 0]).fetch()[0]['distance'] == 0
            db.commit()
    finally:
        changed.close()


@pytest.fixture
def search_docs(dsn):
    shared = recipe(dsn)
    try:
        shared.migrate()
        with shared.open() as db:
            doc = db.table('app.doc')
            for i, body in enumerate(('backup', 'backup recovery instructions', 'restore data',
                                      'backup hidden', 'backup guide'), 1):
                doc.insert(dict(id=i, body=body, code='code'))
            for job in doc.embeddingJobs('body'):
                vector = {1: [1, 0, 0], 2: [0.8, 0.6, 0], 3: [1, 0, 0], 4: [1, 0, 0]}
                if job.pkey in vector:
                    assert doc.storeEmbedding(job, vector[job.pkey])
            assert doc.storeEmbedding(doc.embeddingJobs('code')[1], [1, 0])
            db.execute("UPDATE app.doc SET body='backup backup' WHERE id=1").close()
            db.execute("UPDATE app.doc SET draft=true WHERE id=4").close()
            yield doc
            db.abort()
    finally:
        shared.close()


@pytest.mark.postgresql
def test_vector_distance_metadata(search_docs):
    for options in ({}, dict(limit=1, condition='$id > :min_id', min_id=1)):
        nearest = search_docs.vectorQuery('body', [1, 0, 0], columns='$id', **options)
        assert nearest.compiled.columns[-1].dtype == 'R'
        assert nearest.fetch()[0]['distance'] == 0

    distance = '($body_emb <=> CAST(:target AS vector))'
    query = search_docs.query(
        columns=f'({distance}) AS d, {distance} < 0.1 AS nearby',
        where='$id IN (2, 3, 5)', order_by='$id', target='[1,0,0]')
    assert [c.dtype for c in query.compiled.columns] == ['R', 'B']
    assert query.fetch(row_factory=tuple) == [
        (pytest.approx(0.2), False), (0.0, True), (None, None)]


@pytest.mark.postgresql
def test_vector_macros(search_docs):
    doc = search_docs
    rows = doc.query(columns='$id, #VECRANK AS similarity',
                     where='#VECQUERY($body_emb, :q) AND $id <= 3',
                     order_by='#VECRANK DESC, $id', q=[1, 0, 0]).fetch()
    assert [r['id'] for r in rows] == [1, 3, 2]  # legacy includes stale vectors
    assert rows[-1]['similarity'] == pytest.approx(0.8)
    formula, = doc.query(columns='$similarity', where='#VECQUERY($body_emb,:v) AND $id=2',
                         v=(1, 0, 0)).fetch()
    assert formula['similarity'] == pytest.approx(0.8)
    row, = doc.query(columns='#VECRANK_a AS a, #VECRANK_b AS b, #TSRANK_a AS lexical',
                     where='#VECQUERY_a($body_emb, $body_emb) AND #VECQUERY_b($code_emb,:v) '
                           'AND #TSQUERY_a($body_tsv,:text)', v='[0,1]', text='backup').fetch()
    assert row['a'] == pytest.approx(1) and row['b'] == 0 and row['lexical'] > 0
    with pytest.raises(ValueError, match='distinct'):
        doc.query(where='#VECQUERY($body_emb,:v) AND #VECQUERY($body_emb,:v)', v=[1, 0, 0]).fetch()
    with pytest.raises(ValueError, match='matching'):
        doc.query(columns='#VECRANK_b AS score', where='#VECQUERY($body_emb,:v)', v=[1, 0, 0]).fetch()


@pytest.mark.postgresql
def test_hybrid_fusion(search_docs):
    query = search_docs.hybridQuery('backup', field='body', vector=[1, 0, 0], columns='$id,$body',
                                    condition='$id <> :hidden', hidden=4, exclude_draft=False, candidates=3, limit=3)
    hits = query.fetch()
    assert [r['id'] for r in hits] == [2, 1, 3]
    assert hits[0]['score'] == pytest.approx(1/63 + 1/62)
    assert hits[1]['vector_position'] is None and hits[1]['distance'] is None
    assert hits[2]['text_position'] is None and hits[2]['rank'] is None
    assert query.count() == 3
    assert query.fetchPkeys() == [2, 1, 3]


@pytest.mark.postgresql
def test_hybrid_rerank_and_fallback(search_docs):
    doc = search_docs
    args = dict(field='body', columns='$id', condition='$id <> :hidden', hidden=4)
    rows = doc.hybridQuery('backup', vector=[1, 0, 0], mode='rerank', **args).fetch()
    assert [r['id'] for r in rows] == [2, 1, 5]
    assert rows[1]['distance'] is None and rows[2]['distance'] is None
    rows = doc.hybridQuery('backup', **args).fetch()
    assert [r['id'] for r in rows] == [1, 5, 2]
    with pytest.raises(ValueError, match='mode'):
        doc.hybridQuery('backup', mode='unknown', **args)
    with pytest.raises(ValueError, match='candidates'):
        doc.hybridQuery('backup', candidates=1, **args)


@pytest.mark.postgresql
def test_hybrid_paging_and_visibility(search_docs):
    doc = search_docs
    args = dict(field='body', vector=[1, 0, 0], candidates=3)
    hits = doc.hybridQuery('backup', limit=3, **args).fetch()
    assert [r['pkey'] for r in hits] == [2, 1, 3]
    assert doc.hybridQuery('backup', limit=1, offset=1, **args).fetchPkeys() == [1]
    assert doc.hybridQuery('absent', limit=2, **args).fetchPkeys() == [3, 2]
    assert doc.hybridQuery('absent', mode='rerank', field='body', vector=[1, 0, 0]).fetch() == []
    assert doc.hybridQuery('backup', limit=2, condition='$id IN :ids', ids=[1, 5], **args).fetchPkeys() == [1, 5]
    assert doc.hybridQuery('backup', limit=2, **args).query(columns='$pkey', where='$score > 0.02').fetchPkeys() == [2]


@pytest.mark.parametrize('indexed', [
    {'method': 'btree'}, {'method': 'hnsw', 'with_m': True},
    {'method': 'ivfflat', 'with_lists': 0}, {'method': 'hnsw', 'with_lists': 3},
    {'method': 'hnsw', 'with_m': 40}, {'method': 'ivfflat', 'with_m': 10},
    {'with_ef_construction': 1001}, {'with_ef_construction': 4, 'with_m': 3},
    {'with_m': '8; SELECT 1'}, {'opclass': 'vector_l2_ops'},
])
def test_bad_vector_index(indexed):
    with pytest.raises(ValueError):
        recipe('dbname=test', indexed=indexed)


def test_index_dimension_limit_is_separate_from_storage():
    recipe('dbname=test', size=16000).close()
    recipe('dbname=test', size=2000, indexed=True).close()
    with pytest.raises(ValueError, match='2000'):
        recipe('dbname=test', size=2001, indexed=True)


@pytest.mark.postgresql
@pytest.mark.parametrize('indexed, method, params', [
    (True, 'hnsw', {}),
    ({'method': 'hnsw', 'with_m': 8, 'with_ef_construction': 32},
     'hnsw', {'m': '8', 'ef_construction': '32'}),
    ({'method': 'ivfflat', 'with_lists': 10}, 'ivfflat', {'lists': '10'}),
])
def test_vector_index_plans(dsn, indexed, method, params):
    # Train IVFFlat on representative data. Adding the index must preserve
    # embeddings and must leave the existing GIN and unindexed code field alone.
    from dataclasses import replace
    initial = recipe(dsn)
    try:
        ddl = initial.migration_plan()['sql']
        assert 'USING hnsw' not in ddl and 'USING ivfflat' not in ddl
        initial.migrate()
        with initial.open() as db:
            spec = db.table('app.doc').model.attributes['embedding_fields']['body']
            db.execute("""INSERT INTO app.doc (id, body, body_emb, body_emb_hash)
                          SELECT i, 'backup ' || i, ARRAY[random(),random(),random()]::vector,
                                 :signature || md5('backup ' || i)
                          FROM generate_series(1,4000) i""", dict(signature=spec['signature'])).close()
            db.commit()
    finally:
        initial.close()
    shared = recipe(dsn, indexed=indexed)
    try:
        ddl = shared.migration_plan()['sql']
        assert f'USING {method} ("body_emb" "vector_cosine_ops")' in ddl
        assert 'DROP ' not in ddl and 'code_emb' not in ddl
        shared.migrate()
        assert shared.migration_plan()['empty']
        with shared.open() as db:
            doc = db.table('app.doc')
            db.execute('ANALYZE app.doc').close()
            with psycopg.connect(dsn) as connection:
                name, options = connection.execute(
                    "SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_am a ON c.relam=a.oid "
                    "WHERE c.relnamespace='app'::regnamespace AND a.amname=%s", (method,)).fetchone()
            assert dict(o.split('=') for o in options or []) == params
            assert not doc.embeddingJobs('body')
            for query in (doc.vectorQuery('body', [1, 0, 0], limit=5),
                          doc.hybridQuery('missing', field='body', vector=[1, 0, 0],
                                          limit=5, candidates=10)):
                compiled = query.compiled
                explain = replace(compiled, sql='EXPLAIN ' + compiled.sql, columns=())
                # Verify eligibility independently of server-specific costs on a small fixture.
                db.execute('SET LOCAL enable_seqscan = off').close()
                plans = [row[0] for row in db.execute(explain).fetchall()]
                db.execute('SET LOCAL enable_seqscan = DEFAULT').close()
                assert any(f'Index Scan using {name} ' in line for line in plans), plans
                assert len(query.fetch()) == 5
            db.abort()
    finally:
        shared.close()
