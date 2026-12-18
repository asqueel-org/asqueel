import pytest

from asqueel import SqlDatabaseConfig, UnusedQueryParameterWarning, AsqueelDb


def recipe(local=None):
    class Recipe(SqlDatabaseConfig):
        def main(self, root):
            tables = root.db('bindings').packages().package('app', sqlschema='app', sqlprefix=False).tables()
            invoice = tables.table('invoice', pkey='id')
            invoice.columns().column('id', dtype='I')
            lines = tables.table('line', pkey='id').columns()
            for name in ('id', 'invoice_id', 'amount'):
                lines.column(name, dtype='I')
            definition = dict(table='app.line', columns='SUM($amount)',
                              where='$invoice_id=#THIS.id AND $amount>:floor')
            if local is not None:
                definition['sqlparams'] = local
            invoice.virtual_columns().formulaColumn('total', select=definition, dtype='I')
    return Recipe


def test_query_keyword_consumed_only_in_child_scope_is_recognized():
    db = AsqueelDb(recipe())
    try:
        compiled = db.table('app.invoice').query(columns='$total', floor=5).compiled
        assert compiled.input_parameters == ('floor',)
        assert list(compiled.params.values()) == [5]
        assert compiled.params['floor'] == 5  # External values keep their caller name, as in legacy.
    finally:
        db.closeConnection()


def test_local_parameter_shadow_does_not_consume_unused_caller_keyword():
    db = AsqueelDb(recipe({'floor': 7}))
    try:
        with pytest.warns(UnusedQueryParameterWarning, match="query keyword 'floor' is not used by the query"):
            db.table('app.invoice').query(columns='$total', floor=5).compiled
        compiled = db.table('app.invoice').query(columns='$total', sqlparams={'floor': 5}).compiled
        assert compiled.params['floor'] == 5
        assert sorted(compiled.params.values()) == [5, 7]  # Local binding is mangled independently.
        assert compiled.input_parameters == ()
    finally:
        db.closeConnection()


def test_generated_binding_cannot_capture_explicit_caller_name():
    db = AsqueelDb(recipe())
    try:
        compiled = db.table('app.invoice').query(
            columns='$total', where='$id=:s1_floor', floor=5, s1_floor=99).compiled
        assert compiled.input_parameters == ('floor', 's1_floor')
        assert compiled.params['s1_floor'] == 99
        assert sorted(compiled.params.values()) == [5, 99]
    finally:
        db.closeConnection()


@pytest.mark.parametrize('composed', [False, True])
def test_local_counter_cannot_supply_a_late_public_input(composed):
    db = AsqueelDb(recipe({'floor': 7}))
    try:
        def build():
            q = db.table('app.invoice').query('$id,$total', where='$id=:s1_floor')
            return q.query() if composed else q

        q = build()
        compiled = q.compiled
        assert compiled.missing_parameters == ('s1_floor',)
        assert compiled.value_parameters == ('s1_floor',)
        assert '__asq_s1_floor' in compiled.sql
        assert compiled.sql == build().sqltext
        with pytest.raises(ValueError, match='Missing query parameters: s1_floor'):
            q.fetch()
    finally:
        db.closeConnection()


@pytest.mark.parametrize('params', [{}, {'__asq_s1_floor': 42}])
def test_internal_prefix_is_reserved_even_without_a_default(params):
    db = AsqueelDb(recipe({'floor': 7}))
    try:
        with pytest.raises(ValueError, match='__asq_.*reserved'):
            db.table('app.invoice').query('$id,$total', where='$id=:__asq_s1_floor',
                                          sqlparams=params).compiled
    finally:
        db.closeConnection()
