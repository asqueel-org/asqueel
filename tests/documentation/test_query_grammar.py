"""Contracts for the Python SELECT grammar, examples and composition rules."""
import inspect
from pathlib import Path
import re

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig, UnsupportedFeatureError
from asqueel.application_table import SqlQuery, SqlTable, _ALIASES, _SELECT_OPTIONS, _UNSUPPORTED
from tests.native_support import postgres_dsn

GUIDE = Path(__file__).resolve().parents[2] / 'docs' / 'guide'
PAGE = (GUIDE / 'query-grammar.md').read_text()
GRAMMAR = (GUIDE / 'query.ebnf').read_text()


def test_grammar_is_connected_and_included_in_full():
    sections = re.findall(r'^/\* (.+) \*/$', GRAMMAR, re.M)
    assert re.findall(r'^:start-after: /\* (.+) \*/$', PAGE, re.M) == sections
    assert re.findall(r'^:end-before: /\* (.+) \*/$', PAGE, re.M) == sections[1:]
    rules = re.sub(r'\n[ \t]+\|', ' |', re.sub(r'/\*.*?\*/', '', GRAMMAR))
    pairs = re.findall(r'^(\w+)\s*::= (.*)$', rules, re.M)
    definitions = dict(pairs)
    assert len(definitions) == len(pairs)
    visited, pending = set(), ['query']
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        for ref in re.findall(r'\b\w+\b', re.sub(r'"[^"]+"', '', definitions[name])):
            if ref.isupper():
                assert f'`{ref}`' in PAGE
            else:
                pending.append(ref)
    assert visited == definitions.keys()


def test_public_options_and_methods_are_represented():
    literals = set(re.findall(r'"([^"]+)"', GRAMMAR))
    for cls in (SqlTable, SqlQuery):
        assert list(inspect.signature(cls.query).parameters)[1:4] == ['columns', 'where', 'sqlparams']
    expected = _SELECT_OPTIONS | _ALIASES.keys() | {'columns', 'where', 'sqlparams', 'addPkeyColumn'}
    assert expected <= literals
    regular = GRAMMAR.split('/* PostgreSQL search constructors */')[0]
    assert not (set(re.findall(r'"([^"]+)"', regular)) & (_UNSUPPORTED - {'addPkeyColumn'}))
    for method in ('query', 'tsQuery', 'hybridQuery', 'vectorQuery'):
        assert '.' + method in literals
        params = inspect.signature(getattr(SqlTable, method)).parameters
        assert set(params) - {'self', 'kwargs', 'options_or_bindings'} <= literals
    for method in ('query', 'cte', 'union', 'unionAll', 'intersect', 'except_', 'rollup', 'cube', 'grouping_sets'):
        assert '.' + method in literals and callable(getattr(SqlQuery, method))
    for clause in ('columns', 'where', 'group_by', 'having', 'order_by'):
        assert re.search(rf'^{clause}\s*::=', (GUIDE / 'expressions.ebnf').read_text(), re.M)


@pytest.fixture(params=['sqlite', pytest.param('postgres', marks=pytest.mark.postgresql)])
def session(request):
    cfg = SqlDatabaseConfig()
    root = cfg.source.db('query_reference', implementation=request.param)
    postgres = request.param == 'postgres'
    if postgres:
        root.connection('main', dsn=postgres_dsn())
    else:
        root.connection('main', database=':memory:')
    pkg = root.packages().package('app', sqlprefix=False, sqlschema='pg_temp' if postgres else 'main')
    sale = pkg.table('sale', pkey='id')
    for name in ('id', 'customer_id', 'amount'):
        sale.column(name, dtype='I')
    owner = AsqueelDb(cfg)
    db = owner.open()
    try:
        temporary = 'TEMP ' if postgres else ''
        db.execute(f'CREATE {temporary}TABLE sale(id integer PRIMARY KEY, customer_id integer, amount integer)').close()
        db.execute('INSERT INTO sale VALUES (1,1,100),(2,2,120),(3,1,50),(4,2,75),(5,NULL,10),(6,1,NULL)').close()
        yield db
    finally:
        db.rollback()
        owner.close()


def test_documented_query_chain(session):
    examples = re.findall(r'^```python\n(.*?)^```', PAGE, re.M | re.S)
    assert len(examples) == 4
    env = {'db': session}
    for block in examples:
        exec(block, env)
    assert env['report'].fetch(row_factory=tuple) == [(2, 195), (1, 150)]
    assert env['top'].fetch(row_factory=tuple) == [(2, 120), (1, 100)]
    assert env['combined'].sqltext.upper().count('WITH ') == 1
    assert env['first'].sqltext == (env['a'].unionAll(env['b'].intersect(env['c']))
                                    .query('$id', order_by='$id').sqltext)
    assert env['second'].sqltext == (env['a'].unionAll(env['b']).intersect(env['c'])
                                     .query('$id', order_by='$id').sqltext)


def test_invalid_read_boundaries(session):
    sales = session.table('app.sale')
    eligible = sales.query('$id, $amount')
    with pytest.raises(ValueError, match='empty filter'):
        sales.query(where={})
    with pytest.raises(ValueError, match='base table'):
        eligible.query(where={'id': 1})
    with pytest.raises(ValueError, match='not exposed'):
        eligible.query('$customer_id').compiled
    with pytest.raises(ValueError, match='Invalid CTE'):
        eligible.cte('bad-name')
    with pytest.raises(TypeError, match='requires a query'):
        eligible.union('SELECT 1')
    with pytest.raises(ValueError, match='Duplicate CTE'):
        (eligible.cte('part') | eligible.cte('PART')).compiled
    with pytest.raises(UnsupportedFeatureError, match='base-table'):
        eligible.query(ignorePartition=True).compiled
    with pytest.raises(UnsupportedFeatureError, match='FOR UPDATE'):
        sales.query('$id', for_update=True).query().compiled
