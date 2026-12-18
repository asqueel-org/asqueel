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
        "$id, @invoices.last($qty).id AS latest, @invoices.last($qty).total AS amount,"
        "@invoices.first($qty).id AS earliest, @invoices.last($code).id AS by_code,"
        "@invoices.last($qty).@vat_id.rate AS tax", order_by="$id")
    assert execute(connection, q)[1] == [(1, 2, 20, 3, 3, 10), (2, None, None, None, None, None),
                                        (3, 5, 7, 5, 5, 10)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 3
    assert q.sqltext.count("LIMIT 1") == 3
    assert "\x00" not in q.sqltext


def test_filter_and_sort(model, connection):
    q = model.table("app.customer").query(
        "$id, @invoices.last($total).id AS winner",
        where="@invoices.last($total).total > :minimum",
        order_by="@invoices.last($total).total", minimum=5)
    assert execute(connection, q)[1] == [(3, 5), (1, 4)]
    assert q.sqltext.count("LEFT JOIN LATERAL") == 1


def test_nested_virtual_and_empty(connection):
    config = source("postgres")
    pkg = config.source["db.packages.app"]
    line = pkg.table("line", pkey="id")
    line.column("id", dtype="L")
    line.column("qty", dtype="L")
    line.column("invoice_id", dtype="L").relation("app.invoice.id", relation_name="lines")
    customer = config.source["db.packages.app.tables.customer"]
    customer.virtualRelation("middle", relation="@large_invoices", condition="$total<:cap")
    customer.formulaColumn("initial", "@invoices.first($id).total", dtype="N")
    db = AsqueelDb(config)
    try:
        connection.execute("CREATE TEMP TABLE app_line(id bigint, qty bigint, invoice_id bigint)")
        connection.execute("INSERT INTO app_line VALUES (10,2,1),(11,4,2),(12,4,2),(13,1,5)")
        table = db.table("app.customer")
        q = table.query(
            "$id,@invoices.last($id).id AS invoice,"
            "@invoices.last($id).@lines.last($qty).id AS line_id,"
            "@invoices.last($id).@lines.last($qty).qty AS qty", order_by="$id")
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
            "$id,@middle.first($total).id AS invoice,"
            "@middle.first($total).@lines.last($qty).id AS line_id,"
            "@above_customer.first($total).id AS above,$initial",
            order_by="$id", cap=25)
        assert execute(connection, q)[1] == [(1, 2, 12, 2, 10), (2, None, None, None, None),
                                            (3, None, None, None, 7)]
    finally:
        db.closeConnection()


@pytest.mark.parametrize("arg", ["", "$id ASC", "$id desc", "$id,$qty", "$id,", "$id, ", "id", "abs($id)", ":field"])
@pytest.mark.parametrize("op", ["first", "last"])
def test_invalid_order(model, arg, op):
    with pytest.raises(ValueError, match="exactly one"):
        model.table("app.customer").query(f"@invoices.{op}({arg}).id").compiled


def test_invalid_path(model):
    with pytest.raises(ValueError, match="result field"):
        model.table("app.customer").query("@invoices.last($id)").compiled
    with pytest.raises(UnsupportedFeatureError, match="towards many"):
        model.table("app.invoice").query("@customer_id.first($id).name").compiled
    with pytest.raises(ValueError, match="Unknown column"):
        model.table("app.customer").query("@invoices.last($missing).id").compiled
