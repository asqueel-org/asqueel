import pytest
from asqueel import AsqueelDb, SqlDatabaseConfig


def test_computed_session():
    cfg = SqlDatabaseConfig()
    base = cfg.source.db('shop', implementation='sqlite')
    base.connection(name=':memory:', implementation='sqlite')
    t = base.packages().package('hr', sqlprefix=False).table('employee', pkey='id')
    t.column('id', dtype='I')
    with pytest.raises((AttributeError, ValueError)):
        t.pyColumn('legacy')
    for key in ('py_method', 'required_columns'):
        with pytest.raises((TypeError, ValueError)):
            t.computedColumn('bad', **{key: 'value'})
    t.computedColumn('twice', depends_on='$id', dtype='I')
    t.computedColumn('score', depends_on='$twice', method='plus', dtype='I')
    db = AsqueelDb(cfg)
    try:
        with db.open() as ctx:
            ctx.execute('CREATE TABLE employee (id INTEGER PRIMARY KEY)').close()
            table = ctx.table('hr.employee')
            table.insert(dict(id=7))
            ctx.commit()
            q = table.query(columns='$id AS x,$score AS y')
            assert [c['name'] for c in q.columns] == ['x', 'y']
            with pytest.raises(ValueError, match='computedColumn_twice'):
                q.fetch()
            table.computedColumn_twice = lambda row, *, field: row['id'] * 2
            table.plus = lambda row, *, field: row['twice'] + (field == 'score')
            seen = []
            table.onFetch = lambda rows: seen.extend(dict(r) for r in rows)
            assert q.fetch(row_factory=dict) == [{'x': 7, 'y': 15}]
            assert q.fetchRecord()['y'] == 15
            assert list(q.iterfetch(1))[0][0]['y'] == 15
            assert seen == [{'x': 7, 'y': 15}] * 3
            assert table.query('$id').fetch(row_factory=dict) == [{'id': 7}]
            assert seen[-1] == {'id': 7}
            import io
            import csv
            import json
            out = io.StringIO()
            assert q.fetch(destination=out, format='csv') == 1
            assert list(csv.reader(io.StringIO(out.getvalue()))) == [['x', 'y'], ['7', '15']]
            out = io.StringIO()
            assert q.fetch(destination=out, format='json') == 1
            assert json.loads(out.getvalue()) == [{'x': 7, 'y': 15}]
            assert table.query('$score AS a,$score AS b').fetch(row_factory=dict) == [{'a': 15, 'b': 15}]
            assert table.query('$id,$score', distinct=True).fetch(row_factory=dict) == [{'id': 7, 'score': 15}]
            with pytest.raises(ValueError, match='dependency'):
                table.query(columns='$score', distinct=True).fetch()
    finally:
        db.close()


def test_cache_recomputes_in_the_reading_session(tmp_path):
    from tests.option_tables_support import migrated_db

    def declare(pkg):
        t = pkg.table('invoice', pkey='id')
        t.column('id', dtype='L')
        t.column('amount', dtype='L')
        t.computedColumn('score', depends_on='$amount', dtype='L')

    with migrated_db('sqlite', tmp_path, declare, declare_db=lambda db: db.options().cachedFetch()) as db:
        table = db.table('app.invoice')
        table.insert(dict(id=1, amount=7))
        db.commit()
        table.computedColumn_score = lambda row, *, field: row['amount'] * 2
        table.query('$id,$score AS points').fetch(destinationName='grid:computed')
        cached = table.cached('grid:computed')
        assert cached.query().fetch()[0]['points'] == 14
        assert 'amount' not in cached.query().fetch()[0].keys()
        table.computedColumn_score = lambda row, *, field: row['amount'] * 3
        assert table.cached('grid:computed').query(columns='$points').fetch()[0]['points'] == 21
        with pytest.raises(ValueError, match='computedColumn'):
            cached.query(order_by='$points').fetch()
