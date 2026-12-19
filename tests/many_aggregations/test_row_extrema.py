"""One ordered row per inverse edge, including paths through an empty winner."""
import pytest

from asqueel import AsqueelDb, UnsupportedFeatureError
from .conftest import source
from .test_contracts import execute

pytestmark = pytest.mark.postgresql


@pytest.fixture(scope="module")
def backend():
    return "postgres"


def test_reuse_and_ties(model, connection):
    table = model.table("app.customer")
    q = table.query(
        "$id, @invoices.@max($qty).id AS latest, @invoices.@max($qty).total AS amount,"
        "@invoices.@min($qty).id AS earliest, @invoices.@max($code).id AS by_code,"
        "@invoices.@max($qty).@vat_id.rate AS tax", order_by="$id")
    assert execute(connection, q)[1] == [(1, 2, 20, 3, 3, 10), (2, None, None, None, None, None),
                                        (3, 5, 7, 5, 5, 10)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 3
    assert q.sqltext.count("LIMIT 1") == 3
    assert "\x00" not in q.sqltext


def test_filter_and_sort(model, connection):
    q = model.table("app.customer").query(
        "$id, @invoices.@max($total).id AS winner",
        where="@invoices.@max($total).total > :minimum",
        order_by="@invoices.@max($total).total", minimum=5)
    assert execute(connection, q)[1] == [(3, 5), (1, 4)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 1


@pytest.mark.parametrize("shadow", [True, False])
def test_chosen_row_owns_formula_and_custom_join_conditions(connection, shadow):
    config = source("postgres")
    if shadow:
        config.source["db.packages.app.tables.customer"].formulaColumn("effective_vat", "1", dtype="L")
    invoice = config.source["db.packages.app.tables.invoice"]
    invoice.formulaColumn("effective_vat", "COALESCE($vat_id, 1)", dtype="L").relation("app.vat.id")
    invoice.formulaColumn("matched", "$effective_vat", dtype="L").relation(
        "app.vat.id", cnd="$effective_vat = @matched.id")
    config.source["db.packages.app.tables.vat"].formulaColumn("other", "3 - $id", dtype="L").relation("app.vat.id")
    db = AsqueelDb(config)
    try:
        customers = db.table("app.customer")
        a, b = "@invoices.@max($total)", "@invoices.@min($total)"
        q = customers.query(
            f"$id,{a}.@effective_vat.rate AS highest,{b}.@effective_vat.rate AS lowest,"
            f"{a}.@effective_vat.@other.rate AS chained,{a}.@matched.rate AS matched",
            order_by="$id")
        assert execute(connection, q)[1] == [
            (1, 20, 10, 10, 20), (2, None, None, None, None), (3, 10, 10, 20, 10)]
        assert q.sqltext.count("LEFT JOIN LATERAL") == 2
    finally:
        db.closeConnection()


def test_nested_virtual_and_empty(connection):
    config = source("postgres")
    pkg = config.source["db.packages.app"]
    line = pkg.table("line", pkey="id")
    line.column("id", dtype="L")
    line.column("qty", dtype="L")
    line.column("invoice_id", dtype="L").relation("app.invoice.id", relation_name="lines")
    customer = config.source["db.packages.app.tables.customer"]
    customer.virtualRelation("middle", relation="@large_invoices", condition="$total<:cap")
    customer.formulaColumn("initial", "@invoices.@min($id).total", dtype="N")
    db = AsqueelDb(config)
    try:
        connection.execute("CREATE TEMP TABLE app_line(id bigint, qty bigint, invoice_id bigint)")
        connection.execute("INSERT INTO app_line VALUES (10,2,1),(11,4,2),(12,4,2),(13,1,5)")
        table = db.table("app.customer")
        q = table.query(
            "$id,@invoices.@max($id).id AS invoice,"
            "@invoices.@max($id).@lines.@max($qty).id AS line_id,"
            "@invoices.@max($id).@lines.@max($qty).qty AS qty", order_by="$id")
        expected = connection.execute("""
            WITH invoices AS (
                SELECT *, row_number() OVER (PARTITION BY customer_id ORDER BY id DESC) AS rn
                FROM app_invoice
            ), lines AS (
                SELECT *, row_number() OVER (PARTITION BY invoice_id ORDER BY qty DESC NULLS LAST, id DESC) AS rn
                FROM app_line
            )
            SELECT c.id,i.id,l.id,l.qty FROM app_customer c
            LEFT JOIN invoices i ON i.customer_id=c.id AND i.rn=1
            LEFT JOIN lines l ON l.invoice_id=i.id AND l.rn=1 ORDER BY c.id
        """).fetchall()
        assert expected == [(1, 4, None, None), (2, None, None, None), (3, 5, 13, 1)]
        assert execute(connection, q)[1] == expected
        assert q.sqltext.count("LEFT JOIN LATERAL") == 2
        q = table.query(
            "$id,@middle.@min($total).id AS invoice,"
            "@middle.@min($total).@lines.@max($qty).id AS line_id,"
            "@above_customer.@min($total).id AS above,$initial",
            order_by="$id", cap=25)
        assert execute(connection, q)[1] == [(1, 2, 12, 2, 10), (2, None, None, None, None),
                                            (3, None, None, None, 7)]
    finally:
        db.closeConnection()


@pytest.mark.parametrize("arg", ["", "$id,", "$id, ", "id", ":field"])
@pytest.mark.parametrize("op", ["@min", "@max"])
def test_invalid_order(model, arg, op):
    with pytest.raises(ValueError, match="one or more"):
        model.table("app.customer").query(f"@invoices.{op}({arg}).id").compiled


def test_invalid_path(model):
    with pytest.raises(ValueError, match="result field"):
        model.table("app.customer").query("@invoices.@max($id)").compiled
    with pytest.raises(UnsupportedFeatureError, match="towards many"):
        model.table("app.invoice").query("@customer_id.@min($id).name").compiled
    with pytest.raises(ValueError, match="Unknown column"):
        model.table("app.customer").query("@invoices.@max($missing).id").compiled


def test_extrema_multi_key_and_scalar_min_max(model, connection):
    table = model.table("app.customer")
    q = table.query(
        "$id, @invoices.@min($qty, $total).id AS lo, @invoices.@max($qty,$total).id AS hi,"
        "@invoices.@max($total,$qty).id AS rev, @invoices.min($qty) AS min_qty,"
        "@invoices.max($qty) AS max_qty, @invoices.@min($qty,$total).@vat_id.rate AS tax",
        order_by="$id")
    assert execute(connection, q)[1] == [
        (1, 3, 2, 4, 1, 3, 20), (2, None, None, None, None, None, None), (3, 5, 5, 5, 1, 1, 10)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 3


def test_extrema_reuse_and_ties(model, connection):
    q = model.table("app.customer").query(
        "$id,@invoices.@min($qty).id AS a,@invoices.@min($qty).id AS b,"
        "@invoices.@max($code).id AS c,@invoices.@max($code).id AS d,"
        "@invoices.@max($vat_id,$qty).id AS e", order_by="$id")
    assert execute(connection, q)[1] == [(1, 3, 3, 3, 3, 4), (2, None, None, None, None, None),
                                        (3, 5, 5, 5, 5, 5)]
    assert q.sqltext.count("LIMIT 1") == 3


def test_extrema_chained_virtual_and_parameterized(connection):
    config = source("postgres")
    pkg = config.source["db.packages.app"]
    line = pkg.table("item", pkey="id")
    line.column("id", dtype="L")
    line.column("qty", dtype="L")
    line.column("invoice_id", dtype="L").relation("app.invoice.id", relation_name="items")
    invoice = config.source["db.packages.app.tables.invoice"]
    invoice.virtualRelation("filtered", relation="@items", condition="$qty > :floor")
    customer = config.source["db.packages.app.tables.customer"]
    customer.virtualRelation("direct", table="app.invoice",
                             condition="$customer_id=:var_owner AND $total<:cap", var_owner="$id")
    customer.virtualRelation("subset", relation="@direct", condition="$total>10")
    db = AsqueelDb(config)
    try:
        connection.execute("CREATE TEMP TABLE app_item(id bigint, qty bigint, invoice_id bigint)")
        connection.execute("INSERT INTO app_item VALUES (10,9,1),(11,4,2),(12,4,2),(13,1,2),(14,8,3)")
        table = db.table("app.customer")
        pick = "@subset.@max($qty, $total)"
        item = pick + ".@filtered.@min($qty,$id)"
        q = table.query(
            f"$id,{pick}.id AS invoice,{item}.id AS line_id,{item}.qty AS qty,"
            f"{pick}.@items.sum($qty) AS total",
            where=f"{item}.id IS NOT NULL", order_by=f"{item}.qty,$id", floor=1, cap=40)
        assert execute(connection, q)[1] == [(1, 2, 11, 4, 9)]
        assert q.sqltext.count("LEFT JOIN LATERAL") == q.sqltext.count("LIMIT 1") == 2
        q = table.query(
            "$id,@invoices.@max($id).@items.@max($qty).id AS item,"
            "@invoices.@max($id).@items.count() AS n", order_by="$id")
        assert execute(connection, q)[1] == [(1, None, 0), (2, None, None), (3, None, 0)]
    finally:
        db.closeConnection()


@pytest.mark.parametrize("op", ["@min", "@max"])
@pytest.mark.parametrize("args", ["", "$id,", "$id, :p", "id"])
def test_extrema_reject_invalid_criteria(model, op, args):
    with pytest.raises(ValueError, match="one or more"):
        model.table("app.customer").query(f"@invoices.{op}({args}).id").compiled


def test_extrema_to_one_prefix_and_repeated_choices(model, connection):
    newest = "@invoices.@max($total)"
    first = newest + ".@customer_id.@invoices.@min($total, $id)"
    q = model.table("app.customer").query(
        f"$id,{newest}.id AS hi,{first}.id AS lo,{first}.total AS amount", order_by="$id")
    assert execute(connection, q)[1] == [(1, 4, 1, 10), (2, None, None, None), (3, 5, 5, 7)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 2


def test_extrema_require_many_and_final_field(model):
    with pytest.raises(UnsupportedFeatureError, match="towards many"):
        model.table("app.invoice").query("@customer_id.@max($id).name").compiled
    with pytest.raises(ValueError, match="result field"):
        model.table("app.customer").query("@invoices.@min($qty,$id)").compiled
    with pytest.raises(ValueError, match="Unknown column"):
        model.table("app.customer").query("@invoices.@max($id,$missing).id").compiled
