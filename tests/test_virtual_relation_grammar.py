"""GEP declarations survive translation without virtual inverse generation."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.configuration import _copy_recipe, compose_recipe


def source():
    b = SqlDatabaseConfig()
    pkg = b.source.db('example', implementation='postgres').packages().package('app')
    customer = pkg.table('customer', pkey='id')
    customer.column('id', 'L')
    invoice = pkg.table('invoice', pkey='id')
    invoice.column('id', 'L')
    invoice.column('customer_id', 'L').relation('app.customer.id', relation_name='invoices')
    invoice.column('year', 'L')
    invoice.column('total', 'N')
    return b, customer, invoice


def test_gep_bindings_and_filtered_relations_are_preserved():
    b, customer, invoice = source()
    customer.virtualRelation('selected_invoices', relation='@invoices',
        condition='$total>:var_min AND $year=:ask_year', var_min='$id',
        ask={'title': 'Year', 'fields': [{'name': 'year', 'dtype': 'I'}]})
    with b.contribution('application'):
        customer.virtualRelation('selected_invoices', var_min='$id + 1')
    customer.virtualRelation('direct_invoices', table='app.invoice',
        condition='$customer_id=:var_customer', var_customer='$id')
    customer.virtualRelation('nested', relation='@direct_invoices',
        condition='$total>0')
    for builder in (b, _copy_recipe(b), compose_recipe(b)):
        assert builder.validate_source() == []
        model = AsqueelDb(builder).model
        attrs = model.table('app.customer')['virtualrelation_selected_invoices'].attributes
        assert attrs['condition'] == '$total>:var_min AND $year=:ask_year'
        assert attrs['var_min'] == '$id + 1'
        assert attrs['ask'] == {'title': 'Year', 'fields': [{'name': 'year', 'dtype': 'I'}]}
        assert not {'order_by', 'limit', 'one_one'} & attrs.keys()
        assert model.table('app.customer')['virtualrelation_nested'].attributes['relation'] == '@direct_invoices'
        # The ordinary inverse remains; no virtual relation appears on the target.
        assert model.table('app.customer').relations.get_node('@invoices').attr['joiner']['mode'] == 'M'
        assert not any(r.tag == 'virtualRelation' for r in model.table('app.invoice').values())
    physical = b.render(mode='migration')['root']['schemas']['public']['tables']
    assert not physical['app_customer']['relations']
    assert len(physical['app_invoice']['relations']) == 1


@pytest.mark.parametrize('key,value', [
    ('inverse', 'back'), ('source_parameters', {'a': '$id'}),
    ('parameters', {'a': 1}), ('reverse_name', 'back'),
    ('var_', '$id'), ('unapproved', True),
])
def test_retired_or_unknown_virtual_relation_arguments_are_rejected(key, value):
    b, customer, _ = source()
    with pytest.raises(ValueError, match=f"Element 'virtualRelation' does not accept '{key}'"):
        customer.virtualRelation('bad', relation='@invoices', **{key: value})
    node = customer.virtualRelation('imported', relation='@invoices')
    node.attr[key] = value
    with pytest.raises(ValueError, match=f"Element 'virtualRelation' does not accept '{key}'"):
        b.validate_source()
    with pytest.raises(ValueError, match=f"Element 'virtualRelation' does not accept '{key}'"):
        AsqueelDb(b).model


@pytest.mark.parametrize('condition', [None, '', '   '])
def test_direct_table_requires_condition_in_complete_source(condition):
    b, customer, _ = source()
    customer.virtualRelation('direct', table='app.invoice', condition=condition)
    with pytest.raises(ValueError, match='table.*requires.*condition'):
        b.validate_source()
    with pytest.raises(ValueError, match='table.*requires.*condition'):
        AsqueelDb(b).model


def test_direct_condition_can_be_supplied_by_a_contribution():
    b, customer, _ = source()
    customer.virtualRelation('direct', table='app.invoice')
    with b.contribution('application'):
        customer.virtualRelation('direct', condition='$customer_id=:var_customer', var_customer='$id')
    assert b.validate_source() == []
    attrs = AsqueelDb(b).model.table('app.customer')['virtualrelation_direct'].attributes
    assert attrs['table'] == 'app.invoice'
    assert attrs['condition'] == '$customer_id=:var_customer'


def test_imported_direct_condition_cannot_be_removed():
    b, customer, _ = source()
    node = customer.virtualRelation('direct', table='app.invoice', condition='$total>0')
    node.attr.pop('condition')
    with pytest.raises(ValueError, match='table.*requires.*condition'):
        AsqueelDb(b).model


@pytest.mark.parametrize("options", [
    {"limit": 0}, {"limit": -1}, {"limit": 2, "one_one": True}, {"limit": True}, {"order_by": " "}, {"one_one": 1},
    {"table": "app.invoice", "condition": "$id>0"},
])
def test_invalid_virtual_choices(options):
    b, customer, _ = source()
    with pytest.raises((ValueError, TypeError)):
        customer.virtualRelation("bad", relation="@invoices", **options)
        b.validate_source()


@pytest.mark.parametrize("selector", [
    "@(query=(columns=$id))", "@(group_by=$id)", "@(columns=$id)",
    "@(limit=2)", "@(limit=0)", "@(order_by=)", "@(unknown=$id)", "@(table='app.invoice')",
    "@(order_by=$id,order_by=$total)", "@($total>0, $id>1)",
])
def test_invalid_inline_choices(selector):
    b, _, _ = source()
    with pytest.raises(ValueError):
        AsqueelDb(b).table("app.customer").query(f"@invoices.{selector}.id AS chosen").compiled


def test_virtual_query_model_survives_composition():
    config, customer, _ = source()
    query = dict(table="app.invoice", columns="$year,SUM($total) AS revenue",
                 where="$customer_id=:var_owner", group_by="$year")
    customer.virtualRelation("peak", query=query, var_owner="$id", order_by="$revenue DESC", limit=1)
    for recipe in (config, _copy_recipe(config), compose_recipe(config)):
        assert recipe.validate_source() == []
        db = AsqueelDb(recipe)
        try:
            t = db.table("app.customer")
            sql = t.query("@peak.year AS yr,@peak.revenue AS sales").sqltext
            assert sql.count("GROUP BY") == sql.count("LEFT JOIN LATERAL") == 1
        finally:
            db.close()


@pytest.mark.parametrize("opts", [
    {"query": {}},
    {"query": {"columns": "$id", "table": "app.invoice"}},
    {"query": {"columns": "$id", "where": "$id>0"}},
    {"query": {"columns": "$id", "having": "$id>0"}, "relation": "@invoices"},
    {"query": {"columns": "$id", "order_by": "$id"}, "relation": "@invoices"},
    {"query": {"columns": "$id", "table": "app.invoice"}, "relation": "@invoices"},
    {"query": {"columns": "$id"}, "table": "app.invoice"},
])
def test_query_source_rejects_ambiguous_or_incomplete_declarations(opts):
    config, customer, _ = source()
    with pytest.raises(ValueError):
        customer.virtualRelation("bad", **opts)
        config.validate_source()


@pytest.mark.parametrize("spec", [
    "pivot=($year,[])", "pivot=($year,[2026:2022])", "pivot=($year,[1:999999999])",
    "pivot=($year, :years)", "pivot=($year,[1,1])", "pivot=($year,['paid','Paid'])",
    "pivot=($year,[1]), pivot=($year,[2])", "pivot=(EXTRACT(WHAT FROM $year),[1])",
    "pivot=($year,[1,'two'])", "pivot=($year,[1,])", "pivot=($year,[bad])",
])
def test_invalid_pivot(spec):
    recipe, _, _ = source()
    t = AsqueelDb(recipe).table("app.customer")
    with pytest.raises(ValueError, match="pivot"):
        t.query(f"@invoices.aggregate(count() AS n,{spec})").compiled


def test_pivot_names_and_collisions():
    recipe, _, _ = source()
    t = AsqueelDb(recipe).table("app.customer")
    columns = "@invoices.aggregate(sum($total),pivot=($year,[2025,2022]))"
    assert [c["name"] for c in t.query(columns).columns] == ["_at_invoices_total_sum_2025",
                                                            "_at_invoices_total_sum_2022"]
    with pytest.raises(ValueError, match="Duplicate"):
        t.query(f"$id AS _at_invoices_total_sum_2025,{columns}").compiled
    with pytest.raises(ValueError, match="scalar"):
        t.query("@invoices.aggregate(to_json($id) AS rows,pivot=($year,[1]))").compiled
