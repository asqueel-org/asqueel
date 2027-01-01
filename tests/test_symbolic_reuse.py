"""A previous literal must not change how a symbolic WHERE parameter is compiled."""

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('explicit', [False, True])
def test_symbolic_parameter_after_literal(reverse, explicit):
    model = SqlDatabaseConfig()
    root = model.source.db(implementation='sqlite')
    root.connection(name=':memory:', implementation='sqlite')
    shop = root.packages().package('shop', sqlschema='shop')
    category = shop.table('category', pkey='id')
    category.column('id', dtype='I')
    category.column('name', dtype='T')
    product = shop.table('product', pkey='code')
    product.column('code', dtype='T')
    product.column('name', dtype='T')
    product.column('category_id', dtype='I').relation('shop.category.id')
    db = AsqueelDb(model).open()
    try:
        db.migrate()
        db.table('shop.category').insert(dict(id=1, name='GREEN'))
        table = db.table('shop.product')
        for code in ('TEA', 'GREEN', '$name', '@category_id.name', '$missing'):
            table.insert(dict(code=code, name='TEA', category_id=1))
        db.commit()
        cases = [(r'\$name', '$name'), ('$name', 'TEA'), ('GREEN', 'GREEN'),
                 (r'\@category_id.name', '@category_id.name'), ('@category_id.name', 'GREEN'),
                 ('$missing', '$missing'), ('$code', None)]
        for value, expected in reversed(cases) if reverse else cases:
            args = {'sqlparams': {'other': value}} if explicit else {'other': value}
            query = table.query('$code', '$code = :other', **args)
            assert query.count() == (5 if expected is None else 1)
            assert {r['code'] for r in query.fetch()} == (
                {'TEA', 'GREEN', '$name', '@category_id.name', '$missing'}
                if expected is None else {expected}
            )
    finally:
        db.close()
