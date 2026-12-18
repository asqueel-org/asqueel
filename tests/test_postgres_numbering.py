"""Entity numbering via ordinary Asqueel commands, with a disposable PostgreSQL DB."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

from psycopg.conninfo import make_conninfo
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError


def model(dsn='', *, backend='postgres', rules=None, catalog=False, partition=False):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation=backend, conninfo=dsn)
    if catalog:
        root.options().fullTextCatalog()
    table = root.packages().package('app', sqlschema='app', sqlprefix=False).table('doc', pkey='id')
    table.column('id', dtype='L')
    table.column('num', dtype='A', size=':32')
    table.column('reference', dtype='T')
    table.column('day', dtype='D')
    table.column('series', dtype='T')
    table.column('draft', dtype='B')
    table.column('tenant', dtype='T')
    table.attr.update(draftField='draft')
    if partition:
        table.attr.update(partition_tenant='tenant')
    for field, attrs in (rules or {}).items():
        table.options().numbering(field, **attrs)
    return AsqueelDb(config)


@pytest.fixture
def database(pg_database, pg_params):
    dsn = make_conninfo(dbname=pg_database.get_dbname(), **pg_params)
    opened = []

    def make(rules=None, **kwargs):
        shared = model(dsn, rules=rules or {'num': dict(format='$K-$YYYY$MM-$NNN', code_field='series',
                                                       date_field='day', recycle=True)}, **kwargs)
        opened.append(shared)
        shared.migrate()
        assert shared.migrate()['empty']
        return shared

    yield make
    for shared in opened:
        shared.close()


def doc(n, day=10, **kw):
    return dict(id=n, day=date(2026, 3, day), series='A', **kw)


@pytest.mark.postgresql
def test_recycle_and_preview(database):
    shared = database()
    with shared.open() as db:
        t = db.table('app.doc')
        assert t.guessCounter(doc(1), 'num')['sequence'] == 'A-202603-001'
        assert db.table('_asql_.counter').query().count() == 0
        for n in range(1, 4):
            row = doc(n, 9 + n)
            t.insert(row)
            assert row['num'] == f'A-202603-{n:03}'
        t.delete({'id': 2})
        assert t.freeCounterSequences('num', doc(5)) == [
            dict(number=2, sequence='A-202603-002', date_from=date(2026, 3, 10), date_to=date(2026, 3, 12))]
        assert t.guessCounter(doc(4, 13), 'num')['number'] == 4
        row = doc(4, 11)
        t.insert(row)
        assert row['num'] == 'A-202603-002'
        assert t.lastCounterSequence('num', row) == dict(number=3, date=date(2026, 3, 12))
        assert not t.freeCounterSequences('num', row)
        db.commit()


@pytest.mark.postgresql
def test_strict_manual_and_rollback(database):
    shared = database()
    with shared.open() as db:
        t = db.table('app.doc')
        t.insert(doc(1, num='A-202603-003'))
        db.commit()
        for bad in ['Rossi', 'B-202603-001', 'A-202604-001', 'A-202603-003', 'A-202603-1',
                    'A-202603-000', 'A-202603-１２３']:
            with pytest.raises(ValueError):
                t.insert(doc(2, num=bad))
            db.rollback()
        with pytest.raises(ValueError, match='order'):
            t.insert(doc(2, 12, num='A-202603-001'))
        db.rollback()
        row = doc(3)
        t.insert(row)
        assert row['num'] == 'A-202603-001'
        db.rollback()
        assert t.guessCounter(doc(3), 'num')['number'] == 1


@pytest.mark.postgresql
def test_two_writers_first_number(database):
    shared = database()
    barrier = Barrier(2)

    def allocate(n):
        with shared.open() as db:
            row = doc(n)
            barrier.wait(timeout=10)
            db.table('app.doc').insert(row)
            db.commit()
            return row['num']
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(allocate, (1, 2))) == ['A-202603-001', 'A-202603-002']


@pytest.mark.parametrize('bad', [
    dict(format='$MM-$NN', date_field='day'), dict(format='$YYYY$NN'),
    dict(format='$NN', code='A', code_field='series'), dict(format='$NN', recycle=True),
    dict(format='$NN', starting_value=-1), dict(format='$NN', parameters={'format': '$NNN'}),
    dict(format='$XX-$N'), dict(format='constant'), dict(format='$N', order_field='missing'),
    dict(format='$YY$N', date_field='day', parameters=dict(period='YYMM')),
])
def test_rule_validation(bad):
    with pytest.raises(ValueError):
        model(rules={'num': bad})


def test_disabled_and_read_only_adapters():
    disabled = model(rules={'num': dict(enabled=False)})
    assert '_asql_.counter' not in disabled.model.tables
    disabled.close()
    shared = model(':memory:', backend='sqlite', rules={'num': dict(format='$NN')})
    assert '_asql_.counter' not in shared.model.tables
    with shared.open() as db:
        with pytest.raises(UnsupportedFeatureError, match='PostgreSQL'):
            db.table('app.doc').insert(doc(1))
    shared.close()


@pytest.mark.postgresql
@pytest.mark.parametrize('fmt,expected', [
    ('$K$NN', ['X01', 'X02', 'X03', 'X04']),
    ('$K$YY/$NN', ['X26/01', 'X26/02', 'X26/03', 'X27/01']),
    ('$YYYY$MM-$NN', ['202603-01', '202603-02', '202604-01', '202701-01']),
    ('$YYYY$MM$DD-$NN', ['20260310-01', '20260311-01', '20260401-01', '20270101-01']),
])
def test_periods_and_multiple_fields(database, fmt, expected):
    rules = {'num': dict(format=fmt, date_field='day', code='X'),
             'reference': dict(parameters=dict(format='$K$YY/$NNNNNN', code='A', period='YY',
                                               date_field='day', showOnLoad=True, recycle=True))}
    with database(rules, catalog=True).open() as db:
        t = db.table('app.doc')
        for n, day in enumerate([date(2026, 3, 10), date(2026, 3, 11), date(2026, 4, 1), date(2027, 1, 1)]):
            row = t.insert(dict(id=n + 1, day=day))
            assert row['num'] == expected[n]
            assert row['reference'] == ('A27/000001' if n == 3 else f'A26/{n+1:06}')
        db.commit()


@pytest.mark.postgresql
def test_update_series_and_draft(database):
    with database().open() as db:
        t = db.table('app.doc')
        t.insert(doc(1, draft=True))
        assert t.update(dict(id=1, draft=False))['num'] == 'A-202603-001'
        t.update(dict(id=1, reference='note'))
        assert t.update(dict(id=1, draft=True))['num'] is None
        assert t.insert(doc(2))['num'] == 'A-202603-001'
        db.commit()
        with pytest.raises(ValueError, match='Series changed'):
            t.update(dict(id=2, series='B'))
        db.rollback()
        assert t.update(dict(id=2, series='B', num=None))['num'] == 'B-202603-001'
        assert t.guessCounter(doc(1), 'num')['number'] == 1
        db.commit()


@pytest.mark.postgresql
def test_start_floor_and_overflow(database):
    with database({'num': dict(format='N$NN', starting_value=95)}).open() as db:
        t = db.table('app.doc')
        assert t.insert(dict(id=1))['num'] == 'N96'
        t.delete(dict(id=1))
        assert t.realignCounterColumn('num') == 96
        assert t.realignCounterColumn('num', floor=98) == 98
        assert t.insert(dict(id=2))['num'] == 'N99'
        db.commit()
        with pytest.raises(ValueError, match='capacity'):
            t.insert(dict(id=3))
        db.rollback()


@pytest.mark.postgresql
def test_existing_rows_and_partition(database):
    with database({'num': dict(format='X$NNN')}, partition=True).open() as db:
        t = db.table('app.doc')
        t.sql_insert(dict(id=1, num='X042', tenant='A'))
        assert t.insert(dict(id=2, tenant='A'))['num'] == 'X043'
        assert t.insert(dict(id=3, tenant='B'))['num'] == 'X001'
        db.commit()


@pytest.mark.postgresql
def test_split_merge_and_date_change(database):
    with database().open() as db:
        t = db.table('app.doc')
        for n in range(1, 6):
            t.insert(doc(n, n * 2))
        blocks = db.table('_asql_.counter_block')
        assert blocks.query().count() == 1
        t.delete({'id': 3})
        assert blocks.query().count() == 3
        free, = t.freeCounterSequences('num', doc(1))
        assert (free['date_from'], free['date_to']) == (date(2026, 3, 4), date(2026, 3, 8))
        t.insert(doc(6, 5))
        assert blocks.query().count() == 1
        db.commit()
        with pytest.raises(ValueError, match='order'):
            t.update(dict(id=6, day=date(2026, 3, 9)))
        db.rollback()
        t.update(dict(id=6, day=date(2026, 3, 7)))
        t.delete({'id': 2})
        assert t.freeCounterSequences('num', doc(1))[0]['date_to'] == date(2026, 3, 7)
        db.commit()


@pytest.mark.postgresql
def test_dynamic_method(database, monkeypatch):
    with database({'num': dict(method='counter_num')}).open() as db:
        t = db.table('app.doc')

        def counter_num(self, record):
            return dict(code=record['series'], format='$K$NNN', date_field='day', date_tolerant=True)

        monkeypatch.setattr(type(t), 'counter_num', counter_num, raising=False)
        assert t.insert(doc(1))['num'] == 'A001'
        assert t.insert(doc(2, 1))['num'] == 'A002'
        assert t.insert(dict(doc(3), series='B'))['num'] == 'B001'
        with pytest.raises(ValueError, match='Undeclared'):
            t.formatCounterSequence('other', doc(4), 1)
        db.commit()


@pytest.mark.postgresql
@pytest.mark.parametrize('assign_draft', [True, False])
def test_keep_on_draft(database, assign_draft):
    with database({'num': dict(format='$NNN', order_field='day', recycle=True,
                               assignIfDraft=assign_draft, releaseOnDraft=False)}).open() as db:
        t = db.table('app.doc')
        assert t.insert(doc(1, draft=assign_draft))['num'] == '001'
        t.update(dict(id=1, draft=False))
        t.update(dict(id=1, draft=True))
        assert t.insert(doc(2))['num'] == '002'
        db.commit()


@pytest.mark.postgresql
def test_realign_refuses_foreign_code(database):
    with database().open() as db:
        t = db.table('app.doc')
        t.sql_insert(doc(1, num='ROSSI'))
        db.commit()
        with pytest.raises(ValueError, match='format'):
            t.realignCounterColumn('num', doc(1))
        db.rollback()
        assert db.table('_asql_.counter').query().count() == 0


@pytest.mark.postgresql
@pytest.mark.parametrize('recycle', [False, True])
def test_first_change_is_delete_of_imported_document(database, recycle):
    with database({'num': dict(format='$NNN', order_field='day', recycle=recycle)}).open() as db:
        t = db.table('app.doc')
        t.sql_insert(doc(1, num='001'))
        t.delete({'id': 1})
        assert t.insert(doc(2))['num'] == ('001' if recycle else '002')
        db.commit()


@pytest.mark.postgresql
def test_numbered_primary_key(pg_database, pg_params):
    config = SqlDatabaseConfig()
    root = config.source.db('test', implementation='postgres',
                            conninfo=make_conninfo(dbname=pg_database.get_dbname(), **pg_params))
    table = root.packages().package('app').table('product', pkey='code')
    table.column('code', dtype='T')
    table.options().numbering('code', format='P$NNNN')
    shared = AsqueelDb(config)
    try:
        shared.migrate()
        with shared.open() as db:
            assert db.table('app.product').insert({})['code'] == 'P0001'
            db.commit()
    finally:
        shared.close()


@pytest.mark.postgresql
def test_update_foreign_code_leaves_both_series_unchanged(database):
    with database().open() as db:
        t = db.table('app.doc')
        t.insert(doc(1))
        db.commit()
        with pytest.raises(ValueError, match='format'):
            t.update(dict(id=1, num='ROSSI'))
        db.rollback()
        with pytest.raises(ValueError, match='format'):
            t.update(dict(id=1, series='B', num='A-202603-002'))
        db.rollback()
        assert t.guessCounter(doc(2), 'num')['number'] == 2
        assert t.guessCounter(dict(doc(2), series='B'), 'num')['number'] == 1


@pytest.mark.postgresql
def test_numbered_and_free_fields(database):
    rules = {'num': dict(format='$NNN'), 'reference': dict(enabled=False)}
    with database(rules).open() as db:
        t = db.table('app.doc')
        assert t.insert(dict(id=1, reference='ROSSI'))['num'] == '001'
        t.delete({'id': 1})
        db.commit()
        with pytest.raises(ValueError, match='occupied'):
            t.insert(dict(id=2, num='001'))
        db.rollback()
        assert t.insert(dict(id=2))['num'] == '002'
        db.commit()


@pytest.mark.postgresql
def test_realign_preserves_retired_numbers_inside_non_recycling_series(database):
    with database({'num': dict(format='$NNN')}).open() as db:
        t = db.table('app.doc')
        for n in range(1, 4):
            t.insert(dict(id=n))
        t.delete({'id': 2})
        t.insert(dict(id=4, num='005'))
        assert t.realignCounterColumn('num') == 5
        db.commit()
        with pytest.raises(ValueError, match='occupied'):
            t.insert(dict(id=5, num='002'))
        db.rollback()
        # A skipped number was never assigned and is still available manually.
        assert t.insert(dict(id=6, num='004'))['num'] == '004'
        db.commit()


@pytest.mark.postgresql
def test_realign_uses_updated_order_at_live_boundary(database):
    with database({'num': dict(format='$NNN', order_field='day')}).open() as db:
        t = db.table('app.doc')
        for n in range(1, 4):
            t.insert(doc(n, n))
        t.delete({'id': 2})
        t.sql_update(dict(id=3, day=date(2026, 3, 5)))
        assert t.realignCounterColumn('num') == 3
        assert t.lastCounterSequence('num')['date'] == date(2026, 3, 5)
        db.commit()
