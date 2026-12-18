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

from asqueel import AsqueelDb, SqlDatabaseConfig, UnsupportedFeatureError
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


@pytest.mark.parametrize("legacy", [False, True])
def test_shared_aggregates_match_scalar_subqueries(db, monkeypatch, legacy):
    postgres = db.adapter.dialect == "postgres"
    if legacy and postgres:
        monkeypatch.setattr(db.compiler, "extended_measures", False)
        monkeypatch.setattr(db.compiler, "share_grouped_top", False)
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
    assert ("LEFT JOIN LATERAL" in query.sqltext) == (postgres and legacy)
    if postgres and not legacy:
        assert query.sqltext.count("GROUP BY") == 1
        assert query.sqltext.count("SELECT") == 2


def test_one_override_reaches_all_branches_and_outer_levels(db, monkeypatch):
    invoice = db.table("app.invoice")
    left = invoice.query("$id,$total", where="$total>=:minimum", minimum=80)
    right = invoice.query("$id,$total", where="$total>=:minimum", minimum=50)
    combined = (left | right).query("$id,$total", where="$total<=:minimum", minimum=100)
    q = combined.query("$id", where="$total<=:minimum AND $id>=:start", minimum=100, start=10,
                       order_by="$id")
    plan = q.compiled
    assert plan.parameter_targets["minimum"] == tuple(f"read{i}_minimum" for i in range(1, 5))
    assert plan.parameter_targets["start"] == ("read4_start",)
    assert q.count() == 4
    count_plan = q._compiled_count
    monkeypatch.setattr(q, "_compile", lambda *a, **kw: pytest.fail("unexpected recompilation"))
    assert [r["id"] for r in q.fetch(minimum=70)] == [12, 12]
    assert q.count(minimum=70) == 2
    assert q.fetch(minimum=70, start=13) == []
    assert q.fetch(minimum=None) == []
    assert q.count(minimum=None) == 0
    assert [r["id"] for r in q.fetch(sqlparams={"minimum": 50})] == [11, 11]
    assert [r["id"] for r in q.fetch()] == [10, 10, 11, 12]
    assert q.count() == 4
    assert q.compiled is plan and q._compiled_count is count_plan
    with pytest.raises(ValueError, match="read1_minimum"):
        q.fetch(read1_minimum=10)


@pytest.mark.parametrize("operation", ["union", "unionAll", "intersect", "except_"])
def test_missing_public_parameter_in_one_branch(db, operation):
    invoice = db.table("app.invoice")
    left = invoice.query("$id", where="$total>=:Minimum", Minimum=100)
    right = invoice.query("$id", where="$total<=:Minimum OR $total=:Minimum")
    q = getattr(left, operation)(right).query("$id", order_by="$id")
    assert q.compiled.parameter_targets["Minimum"] == ("read1_Minimum", "read2_Minimum")
    for run in (q.fetch, q.count):
        with pytest.raises(ValueError, match="Missing query parameters: Minimum$"):
            run()
    expected = {"union": [10, 11, 12, 13, 14], "unionAll": [10, 11, 12, 12, 13, 14],
                "intersect": [12], "except_": [10]}[operation]
    assert [r["id"] for r in q.fetch(Minimum=70)] == expected
    assert q.count(Minimum=70) == len(expected)
    assert q.fetch(Minimum=None) == []
    with pytest.raises(ValueError, match="Missing query parameters: Minimum$"):
        q.fetch()


def test_never_partially_rebind_a_collection_or_field_across_branches(db):
    invoice = db.table("app.invoice")
    scalar = invoice.query("$id", where="$id=:choice", choice=10)
    for branch in (invoice.query("$id", where="$id IN :choice", choice=[11, 12]),
                   invoice.query("$id", where="$id=:choice", choice="$id")):
        q = scalar | branch
        with pytest.raises(ValueError, match="scalar parameter"):
            q.fetch(choice=11)


@pytest.mark.parametrize("composed", [False, True])
def test_collection_reuse_without_compilation(db, composed, monkeypatch):
    invoice = db.table("app.invoice")
    q = invoice.query("$id", where="$id IN :ids AND $id <> :ids_0", ids_0=13)
    if composed:
        q = (q | invoice.query("$id", where="$id IN :ids AND $id<>13", ids=[10])).query()
    factor = 2 if composed else 1
    with pytest.raises(ValueError, match="Missing query parameters: ids"):
        q.fetch()
    assert q.count(ids=[]) == 0
    compiled = q.compiled
    monkeypatch.setattr(q, "_compile", lambda *a, **kw: pytest.fail("unexpected recompilation"))
    for ids, expected in [([10], [10]), ([10, 11, 12, 13, None], [10, 11, 12]),
                          ([], []), ((12, 12), [12]), ({14, 11}, [11, 14])]:
        assert sorted(r["id"] for r in q.fetch(ids=ids)) == sorted(expected * factor)
        assert q.count(ids=ids) == len(expected) * factor
        assert q.compiled is compiled
    with pytest.raises(ValueError, match="Missing query parameters: ids"):
        q.fetch()


def test_not_in_empty_null_and_default(db):
    q = db.table("app.invoice").query("$id", where="$who NOT IN :ids", ids=[1])
    assert sorted(r["id"] for r in q.fetch(ids=[])) == [10, 11, 12, 13, 14]
    assert q.fetch(ids=[1, None]) == []
    assert [r["id"] for r in q.fetch(ids=(1, 2))] == [14]
    assert sorted(r["id"] for r in q.fetch()) == [12, 14]


def test_inverse_exists_rebind_and_nesting(db, monkeypatch):
    customer = db.table("app.customer")
    q = customer.query("$id", where="@app_invoice_who.exists($total>:minimum)", order_by="$id")
    with pytest.raises(ValueError, match="Missing query parameters: minimum"):
        q.fetch()
    assert q.count(minimum=0) == 3
    monkeypatch.setattr(q, "_compile", lambda *a, **kw: pytest.fail("unexpected recompilation"))
    assert [r["id"] for r in q.fetch(minimum=50)] == [1, 2]
    assert [r["id"] for r in q.fetch(minimum=70)] == [1]
    assert q.count(minimum=100) == 0
    assert q.fetch(minimum=None) == []
    nested = customer.query(
        "$id", where="@app_invoice_who.exists(@app_line_invoice_id.exists($qty>:qty))",
        order_by="$id",
    )
    assert [r["id"] for r in nested.fetch(qty=5)] == [2]
    assert nested.count(qty=4) == 2
    correlated = customer.query(
        "$id", where="@app_invoice_who.exists(@app_line_invoice_id.exists($invoice_id=#THIS.id))"
    )
    assert correlated.count() == 3
    listed = customer.query("$id", where="@app_invoice_who.exists($total IN :amounts)")
    assert listed.count(amounts=[]) == 0
    assert listed.count(amounts=[50, 70, 100]) == 2
    assert [r["id"] for r in customer.query("$id", where="NOT @app_invoice_who.exists()").fetch()] == [4]


def test_outer_aggregate_cannot_resolve_to_an_internal_looking_output(db):
    customer = db.table("app.customer")
    base = customer.query("$id, $id AS _many_0")
    for expression in ("count()", "sum($total)", "avg($total)", "min($total)", "max($total)"):
        with pytest.raises(UnsupportedFeatureError, match="base query"):
            base.query(f"@app_invoice_who.{expression}").compiled
    valid = customer.query("$id, @app_invoice_who.count() AS n").query(
        "$id", where="$n=0", order_by="$id"
    )
    assert [r["id"] for r in valid.fetch()] == [4]


def test_ordered_child_in_base_query(db):
    customer = db.table("app.customer")
    choice = "@app_invoice_who.last($id)"
    q = customer.query(f"$id, {choice}.total AS amount", order_by="$id")
    if db.adapter.dialect != "postgres":
        with pytest.raises(UnsupportedFeatureError, match="PostgreSQL"):
            _ = q.sqltext
        return
    assert [tuple(r) for r in q.fetch()] == [(1, 50), (2, 70), (3, 20), (4, None)]
    assert q.count() == 4
    outer = q.query("$id", where="$amount>:minimum", order_by="$id")
    assert [r["id"] for r in outer.fetch(minimum=30)] == [1, 2]
    assert [r["id"] for r in outer.fetch(minimum=60)] == [2]
    with pytest.raises(UnsupportedFeatureError, match="base query"):
        q.query(f"{choice}.id AS id").compiled
    nested = customer.query(
        "$id", where="@app_invoice_who.exists(@app_line_invoice_id.last($qty).qty>:minimum)",
        order_by="$id")
    assert [r["id"] for r in nested.fetch(minimum=4)] == [1, 2]
