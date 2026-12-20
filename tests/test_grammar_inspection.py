"""Integration with the optional native syntax inspector."""
import io
import pytest
from genro_bag import Bag

from asqueel.grammar import _binary, inspect_clause, inspect_query


@pytest.fixture
def inspector():
    if not hasattr(Bag, 'from_tytxl'):
        pytest.skip('Requires native genro-bag TYTXL')
    try:
        _binary()
    except RuntimeError as exc:
        pytest.skip(str(exc))


@pytest.mark.parametrize('role, source, kind', [
    ('columns', "@invoices.order_by('$id').aggregate(count() AS n)", 'Bundle'),
    ('where', "@invoices.exists($name = 'caffè' AND $total > :minimum)", 'Exists'),
    ('group_by', '$id, $name', 'Field'),
    ('having', 'sum($total) > :minimum', 'Word'),
    ('order_by', '$name DESC', 'Field'),
    ('formula', '@invoices.sum(@lines.max($qty))', 'Scalar'),
])
def test_clause(inspector, role, source, kind):
    result = inspect_clause(source, role)
    first = result.get_node(role + '.n0')
    assert first.attr['kind'] == kind
    raw = source.encode()

    def check(bag):
        assert list(bag.keys()) == [f'n{i}' for i in range(len(bag))]
        for node in bag.nodes:
            a = node.attr
            assert raw[a['start']:a['end']].decode() == a['text']
            assert a['start'] <= a['body_start'] <= a['body_end'] <= a['end']
            check(node.value)

    check(result[role])
    if role == 'columns':
        assert raw[first.attr['order_start']:first.attr['order_end']] == b"'$id'"
    if role == 'where':
        assert first.attr['rule'] == 'exists'
        assert first.value.nodes[-1].attr['kind'] == 'Parameter'


def test_query(inspector):
    source = ('db.table("app.customer").query(columns="$id, $name, @invoices.sum($total) AS revenue",\n'
              ' where="@invoices.exists($total > :minimum)", minimum=100, order_by="$name")')
    tree = inspect_query(source)
    block = ''.join(tree.to_tytxl())
    stream = io.StringIO(block * 2)
    for _ in range(2):
        _, restored = Bag.from_tytxl(stream)
        assert restored['query.arg2'] == 100
        assert restored.get_node('query.arg1.where.n0').attr['kind'] == 'Exists'
        assert restored.get_node('query.table').attr['name'] == 'app.customer'
    assert not stream.read()


def test_composition(inspector):
    tree = inspect_query('(left | right).cte("both").query("$id").unionAll(another)')
    assert tree.get_node('query.source.source.source').attr['operator'] == '|'
    assert tree.get_node('query.arg0').attr['kind'] == 'Reference'


def test_diagnostics(inspector):
    source = "@invoices.exists($name = 'caffè)'"
    err = inspect_clause(source, 'where').get_node('error').attr
    assert err['code'] == 'missing_close'
    assert err['start'] == err['end'] == len(source.encode())
    tree = inspect_query('db.table("app.doc").query(where=")")')
    assert tree.get_node('query.arg0.error').attr['code'] == 'unexpected_close'


@pytest.mark.parametrize('text', ['db.table(', 'print(1)', 'db.table("x").query(where=f"{name}")',
                                  'db.table("x").query(n=print(1))', 'db.table("x").query(**options)'])
def test_static_only(text, capsys):
    assert inspect_query(text).get_node('error').attr['kind'] == 'Diagnostic'
    assert not capsys.readouterr().out
