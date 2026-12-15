"""Composed reads on every backend: each case compares Asqueel with hand-written SQL.

The same model and rows run on SQLite, PostgreSQL, MySQL, SQL Server and DuckDB. The
reference SQL uses the portable form ``SELECT * FROM (...) UNION SELECT * FROM
(...)``; a limited part writes LIMIT or, on SQL Server, OFFSET ... FETCH. Rows
without ORDER BY are compared as multisets. MySQL and SQL Server read the
GNR_TEST_MYSQL_* and GNR_TEST_MSSQL_* variables of tests/mysql and
tests/adapter_mssql, and skip when no server answers.
"""

import os
from collections import Counter
from operator import add, and_, or_, sub
from uuid import uuid4

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn

SET_OPERATIONS = ((add, "UNION"), (or_, "UNION ALL"), (and_, "INTERSECT"), (sub, "EXCEPT"))
# The named method of each set operation and its operator short form.
NAMED_SET_OPERATIONS = (("union", add), ("unionAll", or_), ("intersect", and_), ("except_", sub))

TABLES = {
    "region": "id integer, name text",
    "customer": "id integer, region_id integer, name text",
    "supplier": "id integer, name text",
    "invoice": "id integer, who integer, vendor integer, total integer",
    "line": "id integer, invoice_id integer, qty integer",
}
ROWS = {
    "region": "(1,'West'),(2,'East')",
    "customer": "(1,1,'Ada'),(2,2,'Bea'),(3,1,'Cal'),(4,NULL,'Dan')",
    "supplier": "(1,'Vendor'),(2,'Firm')",
    "invoice": "(10,1,1,100),(11,1,2,50),(12,2,1,70),(13,NULL,2,30),(14,3,NULL,20)",
    "line": "(100,10,5),(101,10,1),(102,12,7),(103,13,2),(104,NULL,9),(105,14,4)",
}
# Customer of each line through its invoice: 1, 1, 2, NULL, NULL, 3.
LINE_CUSTOMER = (
    "SELECT i.who AS c FROM line l LEFT JOIN invoice i ON i.id = l.invoice_id"
)


def server_params(dialect):
    """Connection fields of a MySQL or SQL Server test server; skip without one."""
    if dialect == "mysql":
        driver = pytest.importorskip("pymysql")
        params = dict(host=os.environ.get("GNR_TEST_MYSQL_HOST", "127.0.0.1"),
                      port=int(os.environ.get("GNR_TEST_MYSQL_PORT", "3306")),
                      user=os.environ.get("GNR_TEST_MYSQL_USER", "root"),
                      password=os.environ.get("GNR_TEST_MYSQL_PASSWORD", ""))
        try:
            driver.connect(connect_timeout=3, **params).close()
        except driver.err.OperationalError as exc:
            pytest.skip(f"No MySQL server answers: {exc}")
        return driver, params
    driver = pytest.importorskip("pymssql")
    if not os.environ.get("GNR_TEST_MSSQL_PASSWORD"):
        pytest.skip("SQL Server tests need GNR_TEST_MSSQL_PASSWORD")
    params = dict(host=os.environ.get("GNR_TEST_MSSQL_HOST", "127.0.0.1"),
                  port=int(os.environ.get("GNR_TEST_MSSQL_PORT", "1433")),
                  user=os.environ.get("GNR_TEST_MSSQL_USER", "sa"),
                  password=os.environ["GNR_TEST_MSSQL_PASSWORD"])
    try:
        driver.connect(login_timeout=3, **params).close()
    except driver.OperationalError as exc:
        pytest.skip(f"SQL Server test server not reachable: {exc}")
    return driver, params


def model(dialect, server=None):
    config = SqlDatabaseConfig()
    extra = {"connect_kwargs": server} if dialect == "mysql" else {}
    root = config.source.db("composed", implementation=dialect, **extra)
    if dialect == "postgres":
        root.connection("main", dsn=postgres_dsn())
        pkg = root.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    elif dialect == "mysql":
        pkg = root.packages().package("app", sqlschema=server["dbname"], sqlprefix=False)
    elif dialect == "mssql":
        root.connection(name=server["dbname"], host=server["host"], port=server["port"],
                        user=server["user"], password=server["password"])
        pkg = root.packages().package("app", sqlschema="dbo", sqlprefix=False)
    elif dialect == "duckdb":
        root.connection(name=server["filename"], implementation="duckdb")
        pkg = root.packages().package("app", sqlschema="main", sqlprefix=False)
    else:
        root.connection("main", database=":memory:")
        pkg = root.packages().package("app", sqlprefix=False)
    region = pkg.table("region", pkey="id")
    region.column("id", dtype="I")
    region.column("name", dtype="T")
    customer = pkg.table("customer", pkey="id")
    customer.column("id", dtype="I")
    customer.column("region_id", dtype="I").relation("app.region.id")
    customer.column("name", dtype="T")
    for name, expr in (("n_invoices", "count(*)"), ("invoiced", "sum($total)")):
        customer.formulaColumn(
            name, dtype="L", select=dict(table="app.invoice", columns=expr, where="$who=#THIS.id")
        )
    supplier = pkg.table("supplier", pkey="id")
    supplier.column("id", dtype="I")
    supplier.column("name", dtype="T")
    invoice = pkg.table("invoice", pkey="id")
    invoice.column("id", dtype="I")
    invoice.column("who", dtype="I").relation("app.customer.id")
    invoice.column("vendor", dtype="I").relation("app.supplier.id")
    invoice.column("total", dtype="I")
    line = pkg.table("line", pkey="id")
    line.column("id", dtype="I")
    line.column("invoice_id", dtype="I").relation("app.invoice.id")
    line.column("qty", dtype="I")
    return config


@pytest.fixture(scope="module", params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.postgresql),
    pytest.param("mysql", marks=pytest.mark.mysql),
    pytest.param("mssql", marks=pytest.mark.mssql),
    "duckdb",
])
def db(request):
    dialect = request.param
    server = None
    if dialect == "duckdb":
        pytest.importorskip("duckdb")
        folder = request.getfixturevalue("tmp_path_factory").mktemp("duckdb")
        server = {"filename": str(folder / "composed.duckdb")}
    if dialect in ("mysql", "mssql"):
        driver, params = server_params(dialect)
        dbname = "asqueel_composed_" + uuid4().hex[:12]
        with driver.connect(autocommit=True, **params) as admin:
            admin.cursor().execute(f"CREATE DATABASE {dbname}")
        server = dict(params, dbname=dbname)
    owner = AsqueelDb(model(dialect, server))
    session = owner.open()
    create = "CREATE TEMP TABLE" if dialect == "postgres" else "CREATE TABLE"
    try:
        for name, columns in TABLES.items():
            if dialect == "mssql":
                columns = columns.replace("text", "nvarchar(100)")
            session.execute(f"{create} {name}({columns})").close()
            session.execute(f"INSERT INTO {name} VALUES {ROWS[name]}").close()
        session.commit()
        yield session
    finally:
        session.rollback()
        owner.close()
        if dialect in ("mysql", "mssql"):
            with driver.connect(autocommit=True, **params) as admin:
                if dialect == "mssql":
                    admin.cursor().execute(f"ALTER DATABASE {dbname} SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
                admin.cursor().execute(f"DROP DATABASE {dbname}")


def limited(db, order_by, count):
    """ORDER BY with a row limit in the reference SQL of the backend."""
    if db.adapter.dialect == "mssql":
        return f"ORDER BY {order_by} OFFSET 0 ROWS FETCH NEXT {count} ROWS ONLY"
    return f"ORDER BY {order_by} LIMIT {count}"


def rows(db, sql, params=None):
    cursor = db._connection_state["connection"].cursor()
    if db.adapter.dialect == "sqlite":
        cursor.execute(sql.replace("%(", ":").replace(")s", ""), params or {})
    elif params:
        cursor.execute(sql, params)
    else:
        cursor.execute(sql)
    result = [tuple(row) for row in cursor.fetchall()]
    cursor.close()
    return result


def fetched(query):
    return [tuple(row) for row in query.fetch()]


def billed(db):
    return db.table("app.invoice").query("$who AS c")


def buyers(db):
    return db.table("app.line").query("@invoice_id.who AS b")


@pytest.mark.parametrize(("operator", "sql_operator"), SET_OPERATIONS)
def test_set_operators_keep_multiplicity_and_nulls(db, operator, sql_operator):
    query = operator(billed(db), buyers(db))
    expected = rows(
        db,
        f"SELECT * FROM (SELECT who AS c FROM invoice) AS a {sql_operator} "
        f"SELECT * FROM ({LINE_CUSTOMER}) AS b",
    )
    assert Counter(fetched(query)) == Counter(expected)
    assert query.count() == len(expected)


@pytest.mark.parametrize(("method", "operator"), NAMED_SET_OPERATIONS)
def test_named_methods_compile_as_their_operators(db, method, operator):
    named = getattr(billed(db), method)(buyers(db))
    short = operator(billed(db), buyers(db))
    assert named.compiled.sql == short.compiled.sql
    assert Counter(fetched(named)) == Counter(fetched(short))


@pytest.mark.parametrize("method", [name for name, _ in NAMED_SET_OPERATIONS])
def test_named_methods_refuse_a_value_that_is_not_a_query(db, method):
    with pytest.raises(TypeError, match="requires a query"):
        getattr(billed(db), method)("SELECT 1")


def test_nested_set_operations_follow_the_python_grouping(db):
    small = db.table("app.invoice").query("$who AS c", where="$total<:t", t=60)
    query = ((billed(db) | buyers(db)) + small) & billed(db)
    expected = rows(
        db,
        "SELECT * FROM ("
        "  SELECT * FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a"
        f"   UNION ALL SELECT * FROM ({LINE_CUSTOMER}) AS b) AS ab"
        "  UNION SELECT * FROM (SELECT who AS c FROM invoice WHERE total < 60) AS s) AS abs"
        " INTERSECT SELECT * FROM (SELECT who AS c FROM invoice) AS a2",
    )
    assert Counter(fetched(query)) == Counter(expected)


def test_query_on_a_grouped_query_filters_orders_and_limits(db):
    totals = db.table("app.invoice").query("$who, SUM($total) AS total", group_by="$who")
    page = totals.query(
        "@who.name AS name, $total", where="$total >= :minimum", minimum=50,
        order_by="$total DESC, $who", limit=2,
    )
    expected = rows(
        db,
        "SELECT c.name, g.total FROM (SELECT who, SUM(total) AS total FROM invoice GROUP BY who) AS g"
        " LEFT JOIN customer c ON c.id = g.who WHERE g.total >= 50 " + limited(db, "g.total DESC, g.who", 2),
    )
    assert fetched(page) == expected


def test_relation_after_a_set_operation_and_one_more_step(db):
    query = (billed(db) + buyers(db)).query(
        "$c, @c.name AS name, @c.@region_id.name AS region", order_by="$c"
    )
    expected = rows(
        db,
        "SELECT u.c, c.name, r.name FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a"
        f" UNION SELECT * FROM ({LINE_CUSTOMER}) AS b) AS u"
        " LEFT JOIN customer c ON c.id = u.c LEFT JOIN region r ON r.id = c.region_id"
        " ORDER BY u.c",
    )
    # Both sides run on the same backend, so NULL sorts in the same place.
    assert fetched(query) == expected


def test_ambiguous_position_stays_readable_and_refuses_navigation(db):
    vendors = db.table("app.invoice").query("$vendor AS v")
    mixed = billed(db) | vendors
    expected = rows(
        db,
        "SELECT * FROM (SELECT who AS c FROM invoice) AS a UNION ALL"
        " SELECT * FROM (SELECT vendor AS v FROM invoice) AS b",
    )
    assert Counter(fetched(mixed.query("$c"))) == Counter(expected)
    with pytest.raises(ValueError, match="No unambiguous projected relation"):
        mixed.query("@c.name AS name").compiled
    with pytest.raises(ValueError, match="No unambiguous projected relation"):
        (billed(db) + buyers(db) + vendors).query("@c.name AS name").compiled


def test_each_branch_keeps_its_order_limit_and_parameters(db):
    top = db.table("app.invoice").query(
        "$who AS c", where="$total>:t", t=40, order_by="$total DESC", limit=2
    )
    heavy = db.table("app.line").query(
        "@invoice_id.who AS b", where="$qty>:t", t=3, order_by="$qty DESC", limit=1
    )
    query = (top | heavy).query("$c", where="$c IS NOT NULL")
    expected = rows(
        db,
        "SELECT * FROM (SELECT * FROM (SELECT who AS c FROM invoice WHERE total > 40 "
        + limited(db, "total DESC", 2) + ") AS a UNION ALL SELECT * FROM (SELECT i.who AS b FROM line l"
        " LEFT JOIN invoice i ON i.id = l.invoice_id WHERE l.qty > 3 " + limited(db, "l.qty DESC", 1)
        + ") AS b) AS u WHERE c IS NOT NULL",
    )
    assert Counter(fetched(query)) == Counter(expected)
    assert query.count() == len(expected)


def test_written_names_keep_their_case_on_every_backend(db):
    named = db.table("app.invoice").query("$who AS Contact", where="$id=:i", i=10)
    expected = [dict(name="Contact", dtype="I", source="app.invoice.who", name_long=None, name_short=None)]
    assert named.columns == expected
    assert db.table("app.invoice").query('$who AS "Contact"').columns == expected
    assert [row["Contact"] for row in named.fetch()] == [1]
    assert fetched(named.query("$Contact")) == [(1,)]
    assert fetched(db.table("app.invoice").query('$who AS "Contact"', where="$id=10").query("$Contact")) == [(1,)]


def test_parts_lose_their_order_unless_a_limit_needs_it(db):
    ordered = db.table("app.invoice").query("$who AS c", order_by="$total DESC")
    top = db.table("app.invoice").query("$who AS c", order_by="$total DESC", limit=2)
    composed = (ordered | top).query("$c", order_by="$c")
    sql = composed.sqltext
    assert sql.count("ORDER BY") == 2  # the limited part and the outer query
    assert "ORDER BY" in ordered.sqltext  # the query alone keeps its order
    expected = rows(
        db,
        "SELECT c FROM (SELECT * FROM (SELECT who AS c FROM invoice) AS a UNION ALL"
        " SELECT * FROM (SELECT who AS c FROM invoice " + limited(db, "total DESC", 2) + ") AS b) AS u ORDER BY c",
    )
    assert fetched(composed) == expected


def test_pkey_terminals_read_pkey_then_the_key_column(db):
    invoices = db.table("app.invoice")
    assert invoices.query("$id, $total", order_by="$id").fetchPkeys() == [10, 11, 12, 13, 14]
    assert invoices.query("$total", addPkeyColumn=True, order_by="$id").fetchPkeys() == [10, 11, 12, 13, 14]
    assert list(invoices.query("$total", addPkeyColumn=True, order_by="$id").fetchAsDict()) == [10, 11, 12, 13, 14]
    with pytest.raises(ValueError, match=r"select \$id or use addPkeyColumn=True"):
        invoices.query("$total").fetchPkeys()
    assert invoices.query("$total", where="$id=:i", i=0).fetchPkeys() == []


def test_shared_aggregates_match_scalar_subqueries(db):
    query = db.table("app.customer").query(
        "$id, $n_invoices AS n, $invoiced AS total",
        where="$n_invoices >= :k", k=1, order_by="$invoiced DESC, $id",
    )
    expected = rows(
        db,
        "SELECT c.id, (SELECT count(*) FROM invoice i WHERE i.who = c.id),"
        " (SELECT sum(total) FROM invoice i WHERE i.who = c.id) FROM customer c"
        " WHERE (SELECT count(*) FROM invoice i WHERE i.who = c.id) >= 1"
        " ORDER BY (SELECT sum(total) FROM invoice i WHERE i.who = c.id) DESC, c.id",
    )
    assert fetched(query) == expected
    assert ("LEFT JOIN LATERAL" in query.sqltext) == (db.adapter.dialect == "postgres")
