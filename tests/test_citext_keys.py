"""Case-insensitive PostgreSQL values cannot identify owners or related rows."""
import pytest

from asqueel import SqlDatabaseConfig


def recipe():
    cfg = SqlDatabaseConfig()
    p = cfg.source.db('d', implementation='postgres').packages().package('app', sqlschema='app', sqlprefix=False)
    customer = p.table('customer', pkey='id')
    customer.column('id', 'T')
    invoice = p.table('invoice', pkey='id')
    invoice.column('id', 'L')
    return cfg, customer, invoice


@pytest.mark.parametrize('kind', ['primary', 'weak', 'remote', 'virtual', 'formula', 'composite'])
def test_invalid_key(kind):
    cfg, customer, invoice = recipe()
    customer.column('code', 'citext' if kind == 'remote' else 'T', unique=True)
    if kind == 'primary':
        cfg.source.get_node('db.packages.app.tables.customer.columns.id').attr['dtype'] = 'CITEXT'
    elif kind == 'composite':
        customer.column('part', 'CiTeXt')
        customer.compositeColumn('both', columns='code,part')
        cfg.source.get_node('db.packages.app.tables.customer').attr['pkey'] = 'both'
    elif kind == 'virtual':
        invoice.column('cid', 'citext')
        customer.virtualRelation('items', table='app.invoice', condition='$cid=:var_owner', var_owner='$code')
    elif kind == 'formula':
        invoice.formulaColumn('cid', dtype='citext', sql_formula='$id').relation('app.customer.code')
    else:
        invoice.column('cid', 'T' if kind == 'remote' else 'citext').relation('app.customer.code')
    for validate in (cfg.validate_model, lambda: cfg.render(mode='migration')):
        with pytest.raises(ValueError, match='citext is forbidden'):
            validate()


@pytest.mark.parametrize('kind', ['weak', 'virtual', 'query', 'select', 'without_fk'])
def test_hint_on_both_physical_ends(kind):
    cfg, customer, invoice = recipe()
    customer.column('code', 'T', unique=True)
    cid = invoice.column('cid', 'T', sqlname='client_key')
    invoice.column('note', 'T')
    if kind == 'virtual':
        customer.virtualRelation('items', table='app.invoice',
                                 condition="$cid=:var_owner AND $note='ok'", var_owner='$code')
    elif kind == 'query':
        customer.virtualRelation('items', query=dict(table='app.invoice', columns='$id', where=':var_owner=$cid'),
                                 var_owner='$code')
    elif kind == 'select':
        customer.formulaColumn('n', dtype='L', select=dict(table='app.invoice',
                               columns='COUNT(*)', where='$cid=#THIS.code'))
    else:
        cid.relation('app.customer.code', foreign_key=kind == 'without_fk')
    result = cfg.render(mode='migration', foreignKeys=False)
    tables = result['root']['schemas']['app']['tables']
    assert tables['customer']['attributes']['relation_keys'] == ['code']
    assert tables['invoice']['attributes']['relation_keys'] == ['client_key']
    assert not tables['invoice']['relations']


@pytest.mark.postgresql
def test_virtual_relation_physical_preflight():
    from uuid import uuid4

    import psycopg
    from psycopg import sql

    from asqueel import AsqueelDb, MigrationError
    from tests.native_support import postgres_dsn

    dsn = postgres_dsn()
    schema = 'keys_' + uuid4().hex[:12]
    cfg = SqlDatabaseConfig()
    pkg = cfg.source.db('d', implementation='postgres', conninfo=dsn).packages().package(
        'app', sqlschema=schema, sqlprefix=False)
    customer = pkg.table('customer', pkey='id')
    customer.column('id', 'T')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', 'L')
    invoice.column('cid', 'T', sqlname='client_key')
    invoice.column('note', 'T')
    customer.virtualRelation('items', table='app.invoice', condition='$cid=:var_owner', var_owner='$id')
    owner = AsqueelDb(cfg)
    with psycopg.connect(dsn, autocommit=True) as conn:
        ident = sql.Identifier(schema)
        try:
            conn.execute('CREATE EXTENSION IF NOT EXISTS citext')
            owner.migrate()
            conn.execute(sql.SQL('ALTER TABLE {}.invoice ALTER COLUMN note TYPE citext').format(ident))
            assert owner.migration_plan()['empty']
            conn.execute(sql.SQL('ALTER TABLE {}.invoice ALTER COLUMN client_key TYPE citext').format(ident))
            for operation in (owner.migration_plan, owner.migrate):
                with pytest.raises(MigrationError, match=rf'{schema}.invoice.client_key: citext'):
                    operation(force=True)
            conn.execute(sql.SQL('ALTER TABLE {}.invoice ALTER COLUMN client_key TYPE text').format(ident))
            assert owner.migration_plan()['empty']
        finally:
            owner.close()
            conn.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(ident))


def test_virtual_relation_through_another_table():
    cfg, customer, invoice = recipe()
    invoice.column('cid', 'T', sqlname='client_key')
    line = cfg.source.get_node('db.packages.app').table('line', pkey='id')
    line.column('id', 'L')
    line.column('invoice_id', 'L').relation('app.invoice.id')
    customer.virtualRelation('lines', table='app.line', condition='@invoice_id.cid=#THIS.id')
    tables = cfg.render(mode='migration')['root']['schemas']['app']['tables']
    assert tables['invoice']['attributes']['relation_keys'] == ['client_key']
