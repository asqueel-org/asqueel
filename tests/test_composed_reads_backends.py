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
from tests.native_support import assert_single_detail_aggregate, postgres_dsn

SET_OPERATIONS = ((add, "UNION"), (or_, "UNION ALL"), (and_, "INTERSECT"), (sub, "EXCEPT"))
# The named method of each set operation and its operator short form.
NAMED_SET_OPERATIONS = (("union", add), ("unionAll", or_), ("intersect", and_), ("except_", sub))

PRODUCT_COLUMNS = "$product_id,SUM($quantity) AS units,SUM($tot_price) AS revenue"
PRODUCT_QUERY = dict(table="app.invoice_row", columns=PRODUCT_COLUMNS,
                     where="@invoice_id.who=:var_customer", group_by="$product_id")

TABLES = {
    "payment": "id integer, who integer, paid_on date, status varchar(12), amount integer",
    "product": "id integer, description text",
    "invoice_row": "id integer, invoice_id integer, product_id integer, quantity integer, tot_price integer",
    "region": "id integer, name text",
    "customer": "id integer, region_id integer, name text",
    "supplier": "id integer, name text",
    "invoice": "id integer, who integer, vendor integer, total integer",
    "line": "id integer, invoice_id integer, qty integer",
    "office": "org_id integer, office_no integer, cutoff integer, hq_no integer, PRIMARY KEY (org_id, office_no)",
    "sale": "id integer, org_id integer, office_no integer, amount integer",
}
ROWS = {
    "payment": ("(1,1,'2022-01-01','paid',10),(2,1,'2022-12-31','paid',20),"
                "(3,1,'2024-02-29','open',NULL),(4,1,'2026-01-01','paid',90),"
                "(5,2,'2025-01-01','open',40),(6,3,NULL,'paid',50)"),
    "product": "(1,'Pen'),(2,'Book')",
    "invoice_row": "(1,10,1,30,100),(2,10,2,1,55),(3,11,2,3,70),(4,12,2,2,35),(5,12,1,8,35),(6,14,2,5,20)",
    "region": "(1,'West'),(2,'East')",
    "customer": "(1,1,'Ada'),(2,2,'Bea'),(3,1,'Cal'),(4,NULL,'Dan')",
    "supplier": "(1,'Vendor'),(2,'Firm')",
    "invoice": "(10,1,1,100),(11,1,2,50),(12,2,1,70),(13,NULL,2,30),(14,3,NULL,20)",
    "line": "(100,10,5),(101,10,1),(102,12,7),(103,13,2),(104,NULL,9),(105,14,4)",
    "office": "(1,1,100,NULL),(1,2,10,1),(2,1,50,NULL),(2,2,20,1)",
    "sale": "(1,1,1,100),(2,1,2,50),(3,1,2,5),(4,2,1,80)",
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


def model(dialect, server=None, *, indexed=False):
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
    customer.formulaColumn("preferred", "COALESCE($region_id, 1)", dtype="I").relation("app.region.id")
    customer.column("name", dtype="T")
    customer.formulaColumn("score", "CASE WHEN $id>2 THEN $preferred*10 ELSE $id END", dtype="I")
    payment = pkg.table("payment", pkey="id")
    payment.column("id", dtype="I")
    payment.column("who", dtype="I").relation("app.customer.id", relation_name="payments")
    payment.column("paid_on", dtype="D")
    payment.formulaColumn("paid_year", "EXTRACT(YEAR FROM $paid_on)", dtype="I")
    payment.aliasColumn("date_alias", relation_path="$paid_on", dtype="D")
    payment.formulaColumn("year_copy", " ( $paid_year ) ", dtype="I")
    payment.aliasColumn("year_alias", relation_path="$year_copy", dtype="I")
    payment.formulaColumn("next_year", "$year_copy + 1", dtype="I")
    payment.column("status", dtype="A")
    payment.column("amount", dtype="I")
    payment.formulaColumn("double_amount", "$amount*2", dtype="I")
    customer.virtualRelation("eligible", relation="@payments", condition="$amount>=:minimum")
    customer.virtualRelation("latest_pair", relation="@payments", order_by="$id DESC", limit=2)
    customer.virtualRelation("recent", table="app.invoice_row", condition="@invoice_id.who=:var_owner",
                             var_owner="$id", order_by="$id DESC", limit=2)
    customer.virtualRelation("newest", relation="@app_invoice_who", condition="$total>=:floor",
                             order_by="$id DESC", limit=2)
    customer.virtualRelation("pairs", query=dict(table="app.invoice_row", where="@invoice_id.who=#THIS.id",
                             columns="$id,SUM($quantity) AS units", group_by="$id"), order_by="$id DESC", limit=2)
    customer.virtualRelation("leaders", query=PRODUCT_QUERY, var_customer="$id",
                             order_by="$revenue DESC", limit=2)
    customer.virtualRelation("top_product", query=PRODUCT_QUERY, var_customer="$id",
                             order_by="$revenue DESC", limit=1)
    for param in ("low", "high"):
        customer.virtualRelation(
            f"top_{param}", order_by="$revenue DESC", limit=1,
            query=dict(PRODUCT_QUERY, where=f"@invoice_id.who=#THIS.id AND $quantity>:{param}",
                       having="SUM($tot_price)>=:floor"))
    customer.virtualRelation("top_supplier", limit=1, order_by="$amount DESC", query=dict(
        table="app.invoice_row", columns="@invoice_id.vendor AS supplier,SUM($tot_price) AS amount",
        where="@invoice_id.who=#THIS.id", group_by="@invoice_id.vendor"))
    customer.virtualRelation("products", query=PRODUCT_QUERY, var_customer="$id")
    customer.virtualRelation("qualified_product", query=PRODUCT_QUERY, var_customer="$id",
                             condition="$revenue>:var_threshold", var_threshold="$id * 15",
                             order_by="$revenue DESC", limit=1)
    customer.virtualRelation("projected", relation="@app_invoice_who",
                             query=dict(columns="$id,$vendor AS supplier,$total * 2 AS doubled",
                                        where="$total>:minimum"), order_by="$doubled DESC", limit=1)
    customer.virtualRelation("best", relation="@app_invoice_who", order_by="$total DESC", limit=1)
    customer.virtualRelation("paid", relation="@app_invoice_who", condition="$total>:floor",
                             order_by="$id DESC", limit=1)
    customer.virtualRelation("specific", table="app.invoice", condition="$who=:var_who AND $id=:wanted",
                             var_who="$id", one_one=True)
    customer.virtualRelation("large", relation="@app_invoice_who", condition="$total >= 70")
    customer.virtualRelation("regional", table="app.invoice", condition="$who=:var_who AND $total>:var_floor",
                             var_who="$id", var_floor="$region_id")
    for name, expr in (("n_invoices", "count(*)"), ("invoiced", "sum($total)")):
        customer.formulaColumn(
            name, dtype="L", select=dict(table="app.invoice", columns=expr, where="$who=#THIS.id")
        )
    for label, slot, threshold in (("lower", "floor", 40), ("equivalent", "other", 40), ("higher", "floor", 80)):
        customer.formulaColumn(
            f"count_{label}", dtype="L",
            select=dict(table="app.invoice", columns="COUNT(*)",
                        where=f"$who=#THIS.id AND $total>=:{slot}", sqlparams={slot: threshold}),
        )
    supplier = pkg.table("supplier", pkey="id")
    supplier.column("id", dtype="I")
    supplier.column("name", dtype="T")
    invoice = pkg.table("invoice", pkey="id")
    invoice.column("id", dtype="I")
    invoice.column("who", dtype="I").relation("app.customer.id")
    invoice.column("vendor", dtype="I").relation("app.supplier.id")
    invoice.column("total", dtype="I")
    invoice.virtualRelation("item_totals", relation="@items",
                            query=dict(columns=PRODUCT_COLUMNS, group_by="$product_id"))
    for i, columns in enumerate(("$product_id,$quantity", "SUM($quantity) AS units")):
        invoice.virtualRelation(f"bad_group_{i}", relation="@items", limit=1,
                                query=dict(columns=columns, group_by="$product_id"))
    invoice.virtualRelation("biggest", relation="@app_line_invoice_id", order_by="$qty DESC", limit=1)
    invoice.formulaColumn("matched", "$who", dtype="I").relation(
        "app.customer.id", cnd="$who=@matched.id AND @matched.@region_id.id IS NOT NULL")
    product = pkg.table("product", pkey="id")
    product.column("id", dtype="I")
    product.column("description", dtype="T")
    detail = pkg.table("invoice_row", pkey="id")
    detail.column("id", dtype="I")
    detail.column("invoice_id", dtype="I").relation("app.invoice.id", relation_name="items")
    detail.column("product_id", dtype="I").relation("app.product.id")
    detail.column("quantity", dtype="I")
    detail.column("tot_price", dtype="I")
    line = pkg.table("line", pkey="id")
    line.column("id", dtype="I")
    line.column("invoice_id", dtype="I").relation("app.invoice.id")
    line.column("qty", dtype="I")
    line.formulaColumn("selected", "$invoice_id", dtype="I").relation(
        "app.invoice.id", cnd="@invoice_id.who=@selected.@matched.id AND $invoice_id=@selected.id")
    line.formulaColumn("regional_invoice", "$invoice_id", dtype="I").relation(
        "app.invoice.id", cnd="$invoice_id=@regional_invoice.id AND @regional_invoice.@who.@region_id.id=1")
    line.formulaColumn("qualified", "$invoice_id", dtype="I").relation(
        "app.invoice.id", cnd="$invoice_id=@qualified.id AND @qualified.@app_line_invoice_id.exists($qty>4)")
    office = pkg.table("office", pkey="identity")
    for field in ("org_id", "office_no", "cutoff", "hq_no"):
        office.column(field, dtype="I")
    office.compositeColumn("identity", columns="org_id,office_no")
    office.compositeColumn("hq", columns="org_id,hq_no").relation(
        "app.office.identity", relation_name="branches")
    office.virtualRelation("recent_sales", relation="@sales", order_by="$id DESC", limit=2)
    office.virtualRelation("large_sales", relation="@sales", condition="$amount > :var_min",
                           var_min="$cutoff")
    sale = pkg.table("sale", pkey="id")
    for field in ("id", "org_id", "office_no", "amount"):
        sale.column(field, dtype="I")
    sale.compositeColumn("office_ref", columns="org_id,office_no").relation(
        "app.office.identity", relation_name="sales")
    if indexed:
        invoice.index("who,total")
        sale.index(["org_id", "office_no", "amount"])
    return config


BACKENDS = [
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.postgresql),
    pytest.param("mysql", marks=pytest.mark.mysql),
    pytest.param("mssql", marks=pytest.mark.mssql),
    "duckdb",
]


@pytest.fixture(scope="module", params=BACKENDS)
def db(request):
    yield from _database(request, request.param)


@pytest.fixture(scope="module")
def python_postgres(request):
    yield from _database(request, "postgres", read_compiler="python")


def _database(request, dialect, *, indexed=False, **options):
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
    owner = AsqueelDb(model(dialect, server, indexed=indexed), **options)
    session = owner.open()
    create = "CREATE TEMP TABLE" if dialect == "postgres" else "CREATE TABLE"
    try:
        for name, columns in TABLES.items():
            if dialect == "mssql":
                columns = columns.replace("text", "nvarchar(100)")
            session.execute(f"{create} {name}({columns})").close()
            session.execute(f"INSERT INTO {name} VALUES {ROWS[name]}").close()
        if indexed:
            session.execute("CREATE INDEX ix_flag_invoice ON invoice(who,total)").close()
            session.execute("CREATE INDEX ix_flag_sale ON sale(org_id,office_no,amount)").close()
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


def test_join_formula_from_nullable_forward_owner(db):
    invoices = db.table("app.invoice")
    base = invoices.query("$id,$who AS client")
    for table, field in ((invoices, "who"), (base, "client")):
        q = table.query(f"$id,@{field}.@preferred.name AS region", order_by="$id")
        assert fetched(q) == [(10, "West"), (11, "West"), (12, "East"), (13, None), (14, "West")]


def test_join_target_path_keeps_unmatched_owners(db):
    q = db.table("app.line").query(
        "$id,@regional_invoice.id AS invoice,@regional_invoice.@who.@region_id.name AS region",
        order_by="$id")
    assert q.sqltext.count("LEFT JOIN") == 3
    assert fetched(q) == [(100, 10, "West"), (101, 10, "West"), (102, None, None),
                          (103, None, None), (104, None, None), (105, 14, "West")]


def test_nested_join_conditions_and_owner_dependency(db):
    q = db.table("app.line").query(
        "$id,@selected.id AS invoice,@selected.@matched.id AS client,"
        "@selected.@matched.@region_id.name AS region,@invoice_id.who AS buyer",
        order_by="$id")
    assert q.sqltext.count("LEFT JOIN") == 4
    assert fetched(q) == [(100, 10, 1, "West", 1), (101, 10, 1, "West", 1),
                          (102, 12, 2, "East", 2), (103, None, None, None, None),
                          (104, None, None, None, None), (105, 14, 3, "West", 3)]


def test_join_target_owns_correlated_test(db):
    q = db.table("app.line").query("$id,@qualified.id AS invoice", order_by="$id")
    assert q.sqltext.count("LEFT JOIN") == 1
    assert fetched(q) == [(100, 10), (101, 10), (102, 12), (103, None), (104, None), (105, None)]


def test_cyclic_sibling_join_conditions_fail_during_compilation():
    config = model("sqlite")
    line = config.source["db.packages.app.tables.line"]
    for field, other in (("primary_link", "alternate_link"), ("alternate_link", "primary_link")):
        line.formulaColumn(field, "$invoice_id", dtype="I").relation(
            "app.invoice.id", cnd=f"@{field}.id=@{other}.id")
    db = AsqueelDb(config)
    with pytest.raises(UnsupportedFeatureError, match="Cyclic JOIN"):
        db.table("app.line").query("@primary_link.id AS chosen").compiled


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


@pytest.mark.parametrize(("operator", "sql_operator"), SET_OPERATIONS)
def test_set_inverse_with_renamed_keys(db, operator, sql_operator):
    customer = db.table("app.customer")
    left = customer.query("$id AS client", where="$id<=3")
    right = customer.query("$id AS other", where="$id>=2")
    combined = operator(left, right)
    q = combined.query("$client,@app_invoice_who.count() AS n,@large.sum($total) AS billed",
                       order_by="$client")
    expected = rows(
        db,
        "SELECT c.id, (SELECT COUNT(*) FROM invoice i WHERE i.who=c.id),"
        " (SELECT SUM(i.total) FROM invoice i WHERE i.who=c.id AND i.total>=70)"
        f" FROM (SELECT id FROM customer WHERE id<=3 {sql_operator}"
        " SELECT id FROM customer WHERE id>=2) AS c ORDER BY c.id",
    )
    assert fetched(q) == expected
    assert q.count() == len(expected)


def test_union_all_same_query_preserves_per_row_counts(db):
    q = db.table("app.customer").query("$id")
    expected = [(1, 2), (2, 1), (3, 1), (4, 0)]
    for combined in (q | q, (q | q).cte("both_lists"), q.cte("first_list") | q.cte("second_list")):
        outer = combined.query("$id,@app_invoice_who.count() AS n", order_by="$id")
        assert fetched(outer) == [row for row in expected for _ in range(2)]


def test_nested_union_composite_owner_and_virtual_filter(db):
    office = db.table("app.office")
    first = office.query("$org_id AS org,$office_no AS num,$cutoff AS threshold", where="$org_id=1")
    second = office.query("$org_id,$office_no,$cutoff", where="$office_no=1")
    third = office.query("$org_id,$office_no,$cutoff", where="$org_id=2")
    combined = (first | (second + third)).cte("locations")
    renamed = combined.query("$num AS branch_no,$threshold AS floor_value,$org AS company")
    q = renamed.query(
        "$company,$branch_no,@sales.count() AS n,@large_sales.sum($amount) AS above_cutoff",
        order_by="$company,$branch_no",
    )
    expected = rows(
        db,
        "SELECT o.org_id, o.office_no,"
        " (SELECT COUNT(*) FROM sale s WHERE s.org_id=o.org_id AND s.office_no=o.office_no),"
        " (SELECT SUM(s.amount) FROM sale s WHERE s.org_id=o.org_id AND s.office_no=o.office_no"
        " AND s.amount>o.cutoff)"
        " FROM (SELECT org_id,office_no,cutoff FROM office WHERE org_id=1 UNION ALL"
        " SELECT * FROM (SELECT org_id,office_no,cutoff FROM office WHERE office_no=1 UNION"
        " SELECT org_id,office_no,cutoff FROM office WHERE org_id=2) AS r) AS o"
        " ORDER BY o.org_id,o.office_no",
    )
    assert fetched(q) == expected == [(1, 1, 1, None), (1, 1, 1, None), (1, 2, 2, 50),
                                      (2, 1, 1, 80), (2, 2, 0, None)]
    filtered = renamed.query("$company,$branch_no", where="@large_sales.exists($amount>:minimum)",
                             order_by="@large_sales.sum($amount) DESC,$company,$branch_no")
    assert filtered.fetch(row_factory=tuple, minimum=0) == [(2, 1), (1, 2)]
    assert filtered.fetch(row_factory=tuple, minimum=50) == [(2, 1)]
    assert filtered.count(minimum=50) == 1


def test_nested_union_requires_each_root_key_and_virtual_input(db):
    office = db.table("app.office")
    valid = office.query("$org_id,$office_no,$cutoff")
    for columns in ("$office_no,$org_id,$cutoff", "$org_id,0 AS office_no,$cutoff",
                    "$org_id,@hq.office_no AS office_no,$cutoff"):
        mixed = (valid | valid) | office.query(columns)
        with pytest.raises(UnsupportedFeatureError, match="primary key"):
            mixed.query("@sales.count() AS n").compiled
    missing = office.query("$org_id")
    with pytest.raises(UnsupportedFeatureError, match="primary key"):
        (missing | missing).query("@sales.count() AS n").compiled
    mixed = valid | office.query("$org_id,$office_no,@hq.cutoff AS cutoff")
    assert mixed.query("@sales.count() AS n").count() == 8
    with pytest.raises(ValueError, match="cutoff"):
        mixed.query("@large_sales.count() AS n").compiled


def test_ordered_union_count_keeps_sort_bindings_and_limits(db):
    customer = db.table("app.customer")
    left = customer.query("$id AS client,$region_id AS region", where="$id<=2")
    right = customer.query("$id,$region_id", where="$id>=2")
    expected = [(1, 2), (2, 1), (2, 1), (3, 1), (4, 0)]
    for page, subset in (({}, expected), ({"limit": 2}, expected[:2]),
                         ({"limit": 3, "offset": 1}, expected[1:4])):
        q = (left | right).query("$client,@regional.count() AS n",
                                 order_by="$client + :shift", **page)
        assert q.count(shift=10) == len(subset)
        assert q.fetch(row_factory=tuple, shift=0) == subset


def test_union_virtual_relation_after_nested_projection(db):
    customer = db.table("app.customer")
    first = customer.query("$id AS client", where="$id<=2")
    second = customer.query("$id", where="$id>=2")
    combined = ((first + second).query("$client AS ref") | first).query("$ref AS code")
    q = combined.query("$code,@large.aggregate(count() AS n, sum($total) AS amount)",
                       order_by="$code")
    assert fetched(q) == [(1, 1, 100)] * 2 + [(2, 1, 70)] * 2 + [(3, 0, None), (4, 0, None)]
    chosen = combined.query("$code,@large.@max($total).id AS best", order_by="$code")
    assert fetched(chosen) == [(1, 10)] * 2 + [(2, 12)] * 2 + [(3, None), (4, None)]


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
def test_shared_aggregates_match_scalar_subqueries(db, monkeypatch, legacy, request):
    postgres = db.adapter.dialect == "postgres"
    if legacy and postgres:
        db = request.getfixturevalue("python_postgres")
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
        assert_single_detail_aggregate(db, query, "invoice")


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


@pytest.mark.parametrize("composed", [False, True])
def test_exists_value_predicate_and_sort(db, composed):
    t = db.table("app.customer")
    if composed:
        t = (t.query("$id", where="$id<=2") | t.query("$id", where="$id>2")).cte("clients")
    test = "@large.exists($total>:minimum)"
    q = t.query(f"$id,{test} AS present", where=test, order_by=f"{test} DESC,$id")
    plan = q.compiled
    assert q.sqltext.count("EXISTS") == 1
    assert q.fetch(row_factory=tuple, minimum=50) == [(1, True), (2, True)]
    assert q.fetch(row_factory=tuple, minimum=70) == [(1, True)]
    assert q.fetch(minimum=None) == []
    assert q.compiled is plan
    assert q.count(minimum=70) == 1
    negated = t.query(f"$id,{test} AS present,NOT {test} AS absent", where=f"NOT {test} AND $id>1",
                      order_by=f"NOT {test},$id")
    assert negated.sqltext.count("EXISTS") == 1
    assert negated.fetch(row_factory=tuple, minimum=70) == [(i, False, True) for i in (2, 3, 4)]
    sort = t.query(f"$id,NOT {test} AS absent", order_by=f"NOT {test} DESC,$id", limit=3)
    assert sort.sqltext.count("EXISTS") == 1
    assert "ORDER BY 2 DESC," in " ".join(sort.sqltext.split())
    assert sort.fetch(row_factory=tuple, minimum=50) == [(3, True), (4, True), (1, False)]
    only_sort = t.query("$id", order_by=f"{test},$id")
    assert only_sort.fetch(row_factory=tuple, minimum=50) == [(3,), (4,), (1,), (2,)]


def test_direct_exists_reuse_preserves_independent_projection_and_or(db):
    customer = db.table("app.customer")
    flag = "@app_invoice_who.exists($total>:minimum)"
    other = "@app_invoice_who.exists($total>:other)"
    q = customer.query(
        f"$id,{flag} AS present,NOT {flag} AS absent,{other} AS independent",
        where=f"{flag} AND $id>0", order_by="$id", minimum=50, other=50,
    )
    assert q.fetch(row_factory=tuple, other=70) == [(1, True, False, True), (2, True, False, False)]
    assert q.fetch(row_factory=tuple, minimum=None) == []
    assert q.sqltext.count("EXISTS") == 2

    # OR can admit a row without an invoice, even with a leading conjunction.
    mixed = customer.query(f"$id,{flag} AS present", where=f"{flag} AND $id>1 OR $id=4", order_by="$id")
    assert mixed.fetch(row_factory=tuple, minimum=60) == [(2, True), (4, False)]

    if db.adapter.dialect == "postgres":
        # Qualified function calls look like field references until the opening
        # parenthesis. Keep each evaluation even for this always-true threshold.
        volatile = '@app_invoice_who.exists("pg_catalog"."random"()>=0)'
        separate = customer.query(f"$id,{volatile} AS present", where=volatile, order_by="$id")
        assert separate.sqltext.count("EXISTS") == 2
        assert separate.fetch(row_factory=tuple) == [(1, True), (2, True), (3, True)]


def test_order_by_projected_expression(db):
    t = db.table("app.customer")
    pred = "(@app_invoice_who.exists($total>:minimum) OR $id=4)"
    q = t.query(f"$id,{pred} AS eligible", order_by=f"{pred} DESC,$id", limit=3)
    assert "ORDER BY 2 DESC" in q.sqltext
    assert q.fetch(minimum=60, row_factory=tuple) == [(1, True), (2, True), (4, True)]
    assert q.fetch(minimum=90, row_factory=tuple) == [(1, True), (4, True), (2, False)]

    calc = "($id+:delta)*2"
    ranked = t.query(f"$id,$score,{calc} AS adjusted", order_by=f"$score DESC,{calc} ASC",
                     limit=2, offset=1)
    assert "ORDER BY 2 DESC,3 ASC" in ranked.sqltext
    assert ranked.fetch(delta=3, row_factory=tuple) == [(4, 10, 14), (2, 2, 10)]


def test_order_by_projected_group_sum(db):
    invoice = db.table("app.invoice")
    q = invoice.query("$who,SUM($total) AS revenue", where="$who IS NOT NULL", group_by="$who",
                      order_by="SUM($total) DESC", limit=2)
    assert "ORDER BY 2 DESC" in q.sqltext
    assert q.fetch(row_factory=tuple) == [(1, 150), (2, 70)]


def test_order_by_independent_expressions(db):
    t = db.table("app.customer")
    q = t.query("$id,$id*:a AS score", order_by="$id*:b DESC", a=1, b=1)
    assert "ORDER BY 2" not in q.sqltext
    assert [r["id"] for r in q.fetch(b=-1)] == [1, 2, 3, 4]
    for expr, order in (("RANDOM()", "RANDOM()"), ("LOWER('a')", "LOWER('b')"),
                        ("$id+1", "($id+1)*2")):
        q = t.query(f"$id,{expr} AS score", order_by=order)
        assert "ORDER BY 2" not in q.sqltext


def test_boolean_inputs_across_derived_reads(db):
    t = db.table("app.customer")
    flags = t.query("$id,$region_id=:region AS local_flag,$id>2 AS older").cte("flags")
    renamed = flags.query("$id,$local_flag AS nearby,NOT $older AS younger").cte("renamed")
    q = renamed.query(
        "$id,$nearby,$younger,($nearby OR $younger) AS either_flag,"
        "CASE WHEN $nearby THEN 10 ELSE 20 END AS weight", order_by="$id")
    assert [c["dtype"] for c in q.columns][1:] == ["B", "B", "B", "I"]
    assert q.fetch(region=1, row_factory=tuple) == [
        (1, True, True, True, 10), (2, False, True, True, 20),
        (3, True, False, True, 10), (4, None, False, None, 20)]
    selected = renamed.query("$id", where="($nearby AND NOT ($younger)) OR $nearby IS NULL",
                             order_by="$id")
    assert selected.fetch(region=1, row_factory=tuple) == [(3,), (4,)]
    assert selected.fetch(region=2, row_factory=tuple) == [(4,)]
    assert selected.count(region=1) == 2
    assert renamed.query("$id", where="NOT $nearby").fetch(region=1, row_factory=tuple) == [(2,)]


def test_boolean_union_and_exists(db):
    t = db.table("app.customer")
    left = t.query("$id,@app_invoice_who.exists($total>:minimum) AS eligible", where="$id<=2")
    right = t.query("$id,$id=4 AS other_name", where="$id>2")
    flags = (left | right).cte("flags").query("$id,$eligible AS active")
    assert flags.columns[1]["dtype"] == "B"
    q = flags.query("$id", where="$active", order_by="$id")
    assert q.fetch(minimum=60, row_factory=tuple) == [(1,), (2,), (4,)]
    assert q.fetch(minimum=90, row_factory=tuple) == [(1,), (4,)]
    assert q.count(minimum=100) == 1


def test_project_boolean_expression_preserves_unknown(db):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists($total>:minimum)"
    q = t.query(
        f"$id,({test} OR $id=4) AS eligible, $region_id=:region AS local_region,"
        f"NOT ({test} OR $region_id=:region) AS excluded,"
        "($id>1 AND $region_id<>:region) AS away, $region_id IS NULL AS missing",
        order_by="$id")
    plan = q.compiled
    assert q.fetch(row_factory=tuple, minimum=60, region=1) == [
        (1, True, True, False, False, False), (2, True, False, False, True, False),
        (3, False, True, False, False, False), (4, True, None, None, None, True)]
    assert q.fetch(row_factory=tuple, minimum=None, region=None)[0] == (
        1, False, None, None, False, False)
    assert q.compiled is plan
    outer = q.cte("eligible_clients").query("$id,$eligible,$excluded", order_by="$id")
    assert outer.fetch(row_factory=tuple, minimum=60, region=1)[-1] == (4, True, None)


def test_projection_operator_metadata(db):
    comparison = "$id <=> 1" if db.adapter.dialect == "mysql" else "$id <= 1"
    q = db.table("app.customer").query(
        f"({comparison}) AS matched, '<=>' AS label", order_by="$id")
    assert [c.dtype for c in q.compiled.columns] == ["B", None]
    assert q.fetch(row_factory=tuple) == [(True, "<=>")] + [(False, "<=>")] * 3


def test_predicate_projection_with_scalar_expressions_and_lists(db):
    q = db.table("app.customer").query(
        "$id, (($id BETWEEN 1 AND 2)) AS early, $name LIKE :pattern AS matches_name,"
        "$id IN :ids AS selected_id, @app_invoice_who.count()>1 AS repeated,"
        "CASE WHEN $id=1 THEN 42 ELSE 7 END AS score,"
        "'A OR B = C' AS label, (CASE WHEN $id=1 THEN 42 ELSE 7 END)>10 AS high_score",
        order_by="$id")
    assert q.fetch(row_factory=tuple, pattern="A%", ids=[1, 4]) == [
        (1, True, True, True, True, 42, "A OR B = C", True),
        (2, True, False, False, False, 7, "A OR B = C", False),
        (3, False, False, False, False, 7, "A OR B = C", False),
        (4, False, False, True, False, 7, "A OR B = C", False)]
    assert q.fetch(row_factory=tuple, pattern=None, ids=[])[0][2:4] == (None, False)


def test_exists_disjunction_and_conditional_projection(db):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists($total>:minimum)"
    q = t.query(f"$id,{test} AS present", where=f"{test} OR $id=:special",
                order_by=f"{test} DESC,$id")
    assert q.fetch(row_factory=tuple, minimum=60, special=4) == [(1, True), (2, True), (4, False)]
    assert q.fetch(row_factory=tuple, minimum=None, special=1) == [(1, False)]
    assert q.count(minimum=60, special=4) == 3
    assert q.sqltext.count("EXISTS") == 1
    # A derived flag is shared by the projection, disjunction and sort.
    # SQL Server also uses this shape to avoid a correlated APPLY spool.
    assert " FROM (SELECT " in q.sqltext
    q = t.query(f"$id,{test} AS present,CASE WHEN {test} THEN 10 ELSE 20 END AS score",
                where=f"NOT ({test} AND $id=1)", order_by="$id")
    assert q.fetch(row_factory=tuple, minimum=60) == [(2, True, 10), (3, False, 20), (4, False, 20)]


def test_exists_or_selective_filter_hidden_fields_and_rebinding(db):
    t = db.table("app.customer")
    test = "@large.exists($total>:minimum)"
    q = t.query(f"$name,{test} AS present,NOT {test} AS absent",
                where=f"($id>=:start and ({test} or $region_id IS NULL)) AND $id<=:end_id",
                order_by=f"NOT {test} DESC,$id")
    plan = q.compiled
    assert q.sqltext.count("EXISTS") == 1
    if db.adapter.dialect != "mssql":
        inner, outer = q.sqltext.rsplit("WHERE", 1)
        assert "start" in inner and "end_id" in inner
        assert "start" not in outer and "end_id" not in outer
        assert "region_id" in outer
    assert q.fetch(row_factory=tuple, start=2, end_id=4, minimum=60) == [
        ("Dan", False, True), ("Bea", True, False)]
    assert q.fetch(row_factory=tuple, start=1, end_id=2, minimum=70) == [("Ada", True, False)]
    assert q.fetch(row_factory=tuple, start=1, end_id=4, minimum=None) == [("Dan", False, True)]
    assert q.compiled is plan


@pytest.mark.parametrize("ranked", [False, True])
def test_exists_or_page_keeps_limit_after_filter(db, ranked):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists($total>:minimum)"
    order = f"{test} DESC,$id" if ranked else "$id"
    q = t.query(f"$id,{test} AS present", where=f"NOT {test} OR $id=2",
                order_by=order, limit=2, offset=1)
    assert q.fetch(row_factory=tuple, minimum=60) == [(3, False), (4, False)]
    assert q.fetch(row_factory=tuple, minimum=110) == [(2, False), (3, False)]
    if db.adapter.dialect != "mssql":
        assert (" FROM (SELECT " in q.sqltext) == ranked
        assert q.sqltext.count("EXISTS") == (1 if ranked else 2)
    # A consuming query can also supply the page. Do not introduce a
    # materialization boundary below an independent outer sort or filter.
    base = t.query(f"$id,{test} AS present", where=f"{test} OR $id=4")
    outer = base.query("$id,$present", where="$id>=2", order_by="$id", limit=1)
    assert outer.fetch(row_factory=tuple, minimum=60) == [(2, True)]
    if db.adapter.dialect != "mssql":
        assert outer.sqltext.count("EXISTS") == 2


def test_exists_or_grouped_composite(db):
    hit = "@sales.exists($amount>:floor)"
    q = db.table("app.office").query(
        f"$org_id,$office_no,{hit} AS present,NOT {hit} AS absent",
        where=f"{hit} OR $office_no=2", order_by="$org_id,$office_no")
    plan = q.compiled
    assert q.fetch(row_factory=tuple, floor=20) == [
        (1, 1, True, False), (1, 2, True, False), (2, 1, True, False), (2, 2, False, True)]
    assert q.fetch(row_factory=tuple, floor=60) == [
        (1, 1, True, False), (1, 2, False, True), (2, 1, True, False), (2, 2, False, True)]
    assert q.fetch(row_factory=tuple, floor=None) == [
        (1, 2, False, True), (2, 2, False, True)]
    assert q.compiled is plan
    if db.adapter.dialect in ("mysql", "sqlite", "mssql"):
        assert "GROUP BY" in q.sqltext and q.sqltext.count("LEFT JOIN") == 1
        assert "EXISTS" not in q.sqltext
    else:
        assert q.sqltext.count("EXISTS") == 1


def test_exists_or_grouped_negative_and_empty(db):
    hit = "@app_invoice_who.exists($total>:threshold)"
    q = db.table("app.customer").query(
        f"$id,{hit} AS present,NOT {hit} AS absent",
        where=f"NOT {hit} OR $id=1", order_by="$id")
    assert q.fetch(row_factory=tuple, threshold=60) == [
        (1, True, False), (3, False, True), (4, False, True)]
    assert q.fetch(row_factory=tuple, threshold=None) == [
        (i, False, True) for i in range(1, 5)]
    assert q.count(threshold=60) == 3


def test_exists_or_point_lookup(db):
    hit = "@app_invoice_who.exists($total>:threshold)"
    q = db.table("app.customer").query(
        f"$id,{hit} AS present", where=f"$id=:pk AND ({hit} OR $id=4)", order_by="$id")
    assert q.fetch(row_factory=tuple, threshold=60, pk=1) == [(1, True)]
    assert q.fetch(row_factory=tuple, threshold=60, pk=3) == []
    assert q.fetch(row_factory=tuple, threshold=60, pk=4) == [(4, False)]
    assert "GROUP BY" not in q.sqltext
    assert q.sqltext.count("EXISTS") == 1


@pytest.fixture(scope="module", params=BACKENDS)
def indexed_db(request):
    yield from _database(request, request.param, indexed=True)


def test_exists_or_declared_covering_keys(indexed_db):
    dialect = indexed_db.adapter.dialect
    hit = "@app_invoice_who.exists($total>:floor)"
    q = indexed_db.table("app.customer").query(
        f"$id,{hit} AS present", where=f"{hit} OR $id=4", order_by="$id")
    assert q.fetch(row_factory=tuple, floor=60) == [(1, True), (2, True), (4, False)]
    assert ("GROUP BY" in q.sqltext) == (dialect in ("mysql", "mssql"))
    hit = "@sales.exists($amount>:floor)"
    q = indexed_db.table("app.office").query(
        f"$org_id,$office_no,{hit} AS present", where=f"{hit} OR $office_no=2",
        order_by="$org_id,$office_no")
    assert q.fetch(row_factory=tuple, floor=60) == [
        (1, 1, True), (1, 2, False), (2, 1, True), (2, 2, False)]
    assert ("GROUP BY" in q.sqltext) == (dialect == "mssql")


def test_exists_or_covering_indexes(db):
    indexes = (("invoice", "who,total"), ("sale", "org_id,office_no,amount"))
    created = []
    try:
        for table, columns in indexes:
            db.execute(f"CREATE INDEX ix_flag_{table} ON {table} ({columns})").close()
            created.append(table)
        test_exists_or_grouped_composite(db)
        test_exists_or_point_lookup(db)
        test_exists_or_keeps_boolean_precedence_and_independent_flags(db)
    finally:
        for table in reversed(created):
            suffix = f" ON {table}" if db.adapter.dialect in ("mysql", "mssql") else ""
            db.execute(f"DROP INDEX ix_flag_{table}{suffix}").close()


def test_exists_or_keeps_boolean_precedence_and_independent_flags(db):
    t = db.table("app.customer")
    a = "@app_invoice_who.exists($total>:low)"
    b = "@app_invoice_who.exists($total>:high)"
    q = t.query(f"$id,{a} AS a,{b} AS b", where=f"$id=4 OR {a} AND NOT ({b} OR $id=3)",
                order_by="$id", low=50, high=50)
    if db.adapter.dialect in ("mysql", "sqlite", "mssql"):
        assert q.sqltext.count("LEFT JOIN") == 1 and q.sqltext.count("GROUP BY") == 1
        assert q.sqltext.count("MAX(CASE") == 2 and "EXISTS" not in q.sqltext
    else:
        assert q.sqltext.count("EXISTS") == 2
    assert fetched(q) == [(4, False, False)]
    assert q.fetch(row_factory=tuple, low=10, high=80) == [(2, True, False), (4, False, False)]
    negated = t.query(f"$id,{a} AS a", where=f"NOT ($id=1 AND ({a} OR $id=2))", order_by="$id")
    assert negated.fetch(row_factory=tuple, low=50) == [(2, True), (3, False), (4, False)]


def test_exists_or_derived_source_collision_and_composition(db):
    t = db.table("app.customer")
    base = t.query("$id,$region_id AS t1_hit").cte("clients")
    test = "@app_invoice_who.exists($total>:minimum)"
    q = base.query(f"$id,$t1_hit,{test} AS present", where=f"{test} OR $t1_hit IS NULL",
                   order_by=f"{test} DESC,$id")
    assert q.sqltext.count("EXISTS") == 1
    assert q.fetch(row_factory=tuple, minimum=60) == [(1, 1, True), (2, 2, True), (4, None, False)]
    assert q.fetch(row_factory=tuple, minimum=None) == [(4, None, False)]


def test_exists_or_parent_list_and_compound_virtual_key(db):
    t = db.table("app.office")
    test = "@large_sales.exists()"
    q = t.query(f"$org_id,$office_no,{test} AS present",
                where=f"$org_id IN :orgs AND ({test} OR $office_no=2)",
                order_by="$org_id,$office_no")
    plan = q.compiled
    assert q.sqltext.count("EXISTS") == 1
    assert q.fetch(row_factory=tuple, orgs=[]) == []
    assert q.fetch(row_factory=tuple, orgs=[1]) == [(1, 2, True)]
    assert q.fetch(row_factory=tuple, orgs=[1, 2]) == [(1, 2, True), (2, 1, True), (2, 2, False)]
    assert q.compiled is plan


def test_exists_or_keywords_inside_values_and_opaque_fallback(db):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists($total>60)"
    q = t.query(f"$id,{test} AS present",
                where=f"$name<>'AND OR' AND ({test} OR $name='Dan')", order_by="$id")
    if db.adapter.dialect in ("mysql", "sqlite", "mssql"):
        assert q.sqltext.count("LEFT JOIN") == 1 and "GROUP BY" in q.sqltext
        assert "EXISTS" not in q.sqltext
    else:
        assert q.sqltext.count("EXISTS") == 1
    assert fetched(q) == [(1, True), (2, True), (4, False)]
    # The AND in BETWEEN is not a conjunction.
    q = t.query(f"$id,{test} AS present",
                where=f"$id BETWEEN 2 AND 4 AND ({test} OR $id=4)", order_by="$id")
    if db.adapter.dialect != "mssql":
        assert q.sqltext.count("EXISTS") == 2
    assert fetched(q) == [(2, True), (4, False)]


def test_exists_or_shared_flag_preserves_scope_and_binding(db):
    t = db.table("app.customer")
    hit = "@app_invoice_who.exists($total>:threshold)"
    q = t.query(f"$id,{hit} AS present,NOT {hit} AS absent",
                where=f"($id>=:start AND ({hit} OR $id=4)) AND $id<=:end_id",
                order_by="$id")
    plan = q.compiled
    assert q.fetch(row_factory=tuple, start=1, end_id=4, threshold=60) == [
        (1, True, False), (2, True, False), (4, False, True)]
    assert q.fetch(row_factory=tuple, start=2, end_id=4, threshold=None) == [(4, False, True)]
    assert q.compiled is plan
    assert q.sqltext.count("EXISTS") == 1

    # A different parameter with the same initial value is a different flag.
    independent = t.query(f"$id,{hit} AS present",
                          where="@app_invoice_who.exists($total>:other) OR $id=4",
                          order_by="$id", threshold=50, other=50)
    assert independent.fetch(row_factory=tuple, threshold=90) == [
        (1, True), (2, False), (4, False)]
    assert independent.sqltext.count("EXISTS") == 2


def test_exists_or_does_not_share_volatile_calls(db):
    t = db.table("app.customer")
    volatile = {"mysql": "RAND()", "mssql": "RAND()", "postgres": '"pg_catalog"."random"()'}
    expr = f"@app_invoice_who.exists({volatile.get(db.adapter.dialect, 'random()')}>0)"
    q = t.query(f"$id,{expr} AS present", where=f"{expr} OR $id=4", order_by="$id")
    assert q.sqltext.count("EXISTS") == 2


def test_exists_rebinding_distinguishes_equal_defaults(db):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists($total>:minimum)"
    q = t.query(f"$id,{test} AS present", where="@app_invoice_who.exists($total>:other)",
                order_by=f"{test} DESC,$id", minimum=50, other=50)
    plan = q.compiled
    assert q.sqltext.count("EXISTS") == 2
    assert fetched(q) == [(1, True), (2, True)]
    assert q.fetch(row_factory=tuple, minimum=70, other=10) == [(1, True), (2, False), (3, False)]
    assert q.compiled is plan


def test_exists_opaque_child_can_be_projected_without_folding(db):
    t = db.table("app.customer")
    test = "@app_invoice_who.exists(@app_line_invoice_id.exists($qty>:qty))"
    q = t.query(f"$id,{test} AS present", order_by=f"{test} DESC,$id")
    assert q.fetch(row_factory=tuple, qty=4) == [(1, True), (2, True), (3, False), (4, False)]
    assert q.sqltext.count("EXISTS") == 4


def test_outer_aggregate_cannot_resolve_to_an_internal_looking_output(db):
    customer = db.table("app.customer")
    base = customer.query("$id, $id AS _many_0")
    for expression in ("count()", "sum($total)", "avg($total)", "min($total)", "max($total)"):
        outer = base.query(f"$_many_0, @app_invoice_who.{expression} AS result", order_by="$id")
        expected = customer.query(f"$id, @app_invoice_who.{expression} AS result", order_by="$id")
        assert outer.fetch(row_factory=tuple) == expected.fetch(row_factory=tuple)
    valid = customer.query("$id, @app_invoice_who.count() AS n").query(
        "$id", where="$n=0", order_by="$id"
    )
    assert [r["id"] for r in valid.fetch()] == [4]


def test_public_relation_names_across_reads(db):
    t = db.table("app.customer")
    q = t.query("$id,@region_id.name,@app_invoice_who.sum($total),@app_invoice_who.exists(),"
                "@app_invoice_who.@max($total).id,@app_invoice_who.max($total),"
                "@app_invoice_who.@($total>:floor,order_by=$id DESC).total,@best.total,"
                "@app_invoice_who.aggregate(count(),avg($total) AS mean)")
    names = ["id", "_at_region_id_name", "_at_app_invoice_who_total_sum", "_at_app_invoice_who_exists",
             "_at_app_invoice_who_at_max_total_id", "_at_app_invoice_who_total_max",
             "_at_app_invoice_who_at_total_id_desc_total", "_at_best_total", "_at_app_invoice_who_count", "mean"]
    assert [c["name"] for c in q.columns] == names
    row = q.fetch(floor=30)[0]
    assert list(row.keys()) == names
    outer = q.cte("named").query("$id,$_at_app_invoice_who_total_sum,$_at_app_invoice_who_at_total_id_desc_total",
                                where="$_at_app_invoice_who_exists", order_by="$id")
    assert outer.fetch(floor=30, row_factory=tuple) == [(1, 150, 50), (2, 70, 70), (3, 20, None)]
    assert outer.fetch(floor=80, row_factory=tuple)[0] == (1, 150, 100)


def test_year_formula_projection_and_filter(db):
    t = db.table("app.payment")
    q = t.query("$id,$paid_year,$year_copy,$year_alias", order_by="$id")
    assert [c["name"] for c in q.columns] == ["id", "paid_year", "year_copy", "year_alias"]
    assert q.columns[1]["dtype"] == "I"
    assert q.fetch(row_factory=tuple) == [
        (i, year, year, year) for i, year in enumerate((2022, 2022, 2024, 2026, 2025, None), 1)
    ]
    match = t.query("$id", where="$year_copy=:wanted", order_by="$id")
    assert match.fetch(wanted=2022, row_factory=tuple) == [(1,), (2,)]
    assert match.fetch(wanted=2024, row_factory=tuple) == [(3,)]


@pytest.mark.parametrize("limit", [None, 2])
def test_year_formula_has_the_same_plan_as_explicit_pivot(db, limit):
    t = db.table("app.customer")

    def pivot(dimension):
        return t.query("$id,$name,@payments.aggregate(count() AS n,sum($amount) AS total,"
                       f"pivot=({dimension},[2022:2026]))", order_by="$name,$id", limit=limit)

    explicit = pivot("EXTRACT(YEAR FROM $paid_on)")
    expected = explicit.fetch(row_factory=tuple)
    for dimension in ("$paid_year", "$year_copy", "$year_alias", "EXTRACT(YEAR FROM $date_alias)"):
        q = pivot(dimension)
        assert q.compiled.columns == explicit.compiled.columns
        assert q.sqltext == explicit.sqltext
        assert q.fetch(row_factory=tuple) == expected
    if db.adapter.dialect == "postgres":
        assert explicit.sqltext.count("FILTER (WHERE") == 8
        if limit:
            assert explicit.sqltext.index("LIMIT 2") < explicit.sqltext.index("LEFT JOIN LATERAL")
        else:
            assert "GROUP BY" in explicit.sqltext and "LATERAL" not in explicit.sqltext


def test_year_formula_keeps_the_per_customer_limit(db):
    q = db.table("app.customer").query(
        "$id,@latest_pair.aggregate(count() AS n,pivot=($year_copy,[2022,2024,2025,2026]))",
        order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 0, 1, 0, 1), (2, 0, 0, 1, 0),
                                         (3, 0, 0, 0, 0), (4, 0, 0, 0, 0)]


def test_year_formula_is_not_folded_inside_arithmetic(db):
    q = db.table("app.customer").query(
        "$id,@payments.aggregate(count() AS n,pivot=($next_year,[2023,2025]))", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, 1), (2, 0, 0), (3, 0, 0), (4, 0, 0)]


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "duckdb", "mysql", "mssql"])
def test_aggregate_alias_compiles_without_connection(dialect):
    server = dict(dbname="sample", host="localhost", port=1433, user="sample",
                  password="", filename=":memory:")
    owner = AsqueelDb(model(dialect, server))
    try:
        table = owner.table("app.customer")
        for expression, names in (
            ("@payments.aggregate(count() AS n, sum($amount) AS total)", ["n", "total"]),
            ("@payments.aggregate(count() AS n, pivot=(EXTRACT(YEAR FROM $paid_on),[2022:2026]))",
             [f"n_{year}" for year in range(2022, 2026)]),
            ("@payments.aggregate(order_by='$id DESC', sum($amount) AS total)", ["total"]),
        ):
            canonical = table.query(expression)
            assert canonical.compiled.sql
            assert [col["name"] for col in canonical.columns] == names
            with pytest.raises(UnsupportedFeatureError):
                table.query(expression.replace(".aggregate(", ".aggr(")).compiled
        assert not owner._connections
    finally:
        owner.closeConnection()


@pytest.mark.parametrize("operation", ["aggregate"])
def test_pivot_years(db, operation):
    t = db.table("app.customer")
    q = t.query(f"$id,@payments.{operation}(count() AS n,sum($amount) AS total,"
                "pivot=(EXTRACT(YEAR FROM $paid_on),[2022:2026]))", order_by="$id")
    assert [c["name"] for c in q.columns] == ["id", "n_2022", "total_2022", "n_2023", "total_2023",
                                             "n_2024", "total_2024", "n_2025", "total_2025"]
    assert q.fetch(row_factory=tuple) == [(1, 2, 30, 0, None, 1, None, 0, None),
                                          (2, 0, None, 0, None, 0, None, 1, 40),
                                          (3, 0, None, 0, None, 0, None, 0, None),
                                          (4, 0, None, 0, None, 0, None, 0, None)]
    sql = q.sqltext
    assert sql.count(db.adapter.adaptSqlName("payment") + " AS ") == 1
    if db.adapter.dialect == "postgres":
        assert sql.count("FILTER (WHERE") == 8 and sql.count("GROUP BY") == 1
    assert q.query("$id,$n_2024,$total_2022", where="$n_2024>0").fetch(row_factory=tuple) == [(1, 1, 30)]


def test_pivot_matches_independent_aggregates(db):
    t = db.table("app.customer")
    q = t.query("$id,@payments.aggregate(count() AS n,sum($amount) AS total,"
                "pivot=(EXTRACT(YEAR FROM $paid_on),[2022:2026]))", order_by="$id")
    measures = []
    for year in range(2022, 2026):
        for fn in ("COUNT(*)", "SUM(p.amount)"):
            measures.append(f"(SELECT {fn} FROM payment p WHERE p.who=c.id "
                            f"AND p.paid_on>='{year}-01-01' AND p.paid_on<'{year+1}-01-01') "
                            f"AS m{len(measures)}")
    cur = db.execute("SELECT c.id, " + ", ".join(measures) + " FROM customer c ORDER BY c.id")
    try:
        expected = [tuple(row) for row in cur.fetchall()]
    finally:
        cur.close()
    assert len(expected) == 4
    assert q.fetch(row_factory=tuple) == expected


def test_pivot_month_and_day(db):
    t = db.table("app.customer")
    q = t.query("$id,@payments.aggregate(pivot=(extract(month from $paid_on), [12,1,2]), count() AS n),"
                "@payments.aggregate(sum($amount) AS x,pivot=(EXTRACT(DAY FROM $paid_on),[1,31]))",
                where="$id=1")
    assert [c["name"] for c in q.columns] == ["id", "n_12", "n_1", "n_2", "x_1", "x_31"]
    assert q.fetch(row_factory=tuple) == [(1, 1, 2, 1, 100, 20)]
    sql = q.sqltext.upper()
    expected = {"sqlite": "STRFTIME(", "mssql": "DATEPART("}
    assert expected.get(db.adapter.dialect, "EXTRACT(") in sql


def test_pivot_virtual_rebind_and_limit(db):
    t = db.table("app.customer")
    q = t.query("$id,@eligible.aggregate(count() AS n,sum($double_amount) AS s,"
                "pivot=($status,['open','paid']))", order_by="$id", limit=2)
    assert q.fetch(minimum=20, row_factory=tuple) == [(1, 0, None, 2, 220), (2, 1, 80, 0, None)]
    assert q.fetch(minimum=60, row_factory=tuple) == [(1, 0, None, 1, 180), (2, 0, None, 0, None)]
    q = t.query("@latest_pair.aggregate(count() AS n,sum($amount) AS s,pivot=($status,['paid','open']))",
                where="$id=1")
    assert q.fetch(row_factory=tuple) == [(1, 90, 1, None)]


def test_pivot_projected_group(db):
    q = db.table("app.customer").query(
        "@products.aggregate(sum($revenue) AS rev,pivot=($product_id,[2,1,3]))", where="$id=1")
    assert q.fetch(row_factory=tuple) == [(125, 100, None)]


def test_table_measures_share_window(db):
    t = db.table("app.customer")
    q = t.query("$id,@regional.aggregate(count() AS n,sum($total) AS amount),@regional.count() AS again",
                order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, 150, 2), (2, 1, 70, 1), (3, 1, 20, 1), (4, 0, None, 0)]
    if db.adapter.dialect == "postgres":
        assert q.sqltext.count("LEFT JOIN LATERAL") == q.sqltext.count("COUNT(") == 1
        single = t.query("$id,@regional.sum($total) AS amount", order_by="$id", limit=1)
        assert "LATERAL" not in single.sqltext
        assert single.fetch(row_factory=tuple) == [(1, 150)]


def test_reject_inline_sources(db):
    t = db.table("app.customer")
    for expr in ("@(table='app.invoice',condition=$who=#THIS.id).id",
                 "@(query=(table='app.invoice',columns=$id,where=$who=#THIS.id)).id",
                 "@app_invoice_who.@(query=(columns=$id)).id",
                 "@app_invoice_who.@(table='app.invoice').id"):
        for opts in (dict(columns=f"{expr} AS bad"), dict(where=f"{expr}>1"), dict(order_by=expr)):
            with pytest.raises(ValueError, match="requires a relation|Invalid or repeated"):
                t.query(**opts).compiled


def test_direct_selection_names_and_union(db):
    t = db.table("app.customer")
    inline = "@app_invoice_who.@(order_by=$total DESC).id"
    q = t.query(f"$id,{inline},@app_invoice_who.@max($total,$id ASC).id", order_by="$id")
    assert [c["name"] for c in q.columns] == [
        "id", "_at_app_invoice_who_at_total_desc_id", "_at_app_invoice_who_at_max_total_id_asc_id"]
    assert q.fetch(row_factory=tuple) == [(1, 10, 10), (2, 12, 12), (3, 14, 14), (4, None, None)]
    cols = "$id,@app_invoice_who.count(),@app_invoice_who.sum($total)"
    left = t.query(cols, where="$id<=2")
    right = t.query(cols, where="$id>2")
    merged = (left | right).cte("merged").query(
        "$id,$_at_app_invoice_who_total_sum", where="$_at_app_invoice_who_count>0", order_by="$id")
    assert merged.fetch(row_factory=tuple) == [(1, 150), (2, 70), (3, 20)]


def test_computed_aggregate_requires_a_projection_alias(db):
    customer = db.table("app.customer")
    for expression in (
        "@large.sum($total*3.5)", "@large.min($total+$id)", "@large.avg(COALESCE($total,0))",
        "@large.count(DISTINCT $total)", "@large.sum(@app_line_invoice_id.sum($qty))",
        "@large.aggregate(count() AS n,sum($total*:scale))",
        "@large.@max($total).@app_line_invoice_id.sum($qty*2)",
        "COALESCE(@large.sum($total*2),0)",
    ):
        with pytest.raises(ValueError, match="explicit AS"):
            customer.query(expression).compiled

    expr = "@large.sum($total*:scale)"
    q = customer.query(f"$id,{expr} AS amount,@large.aggregate(max($total*2) AS doubled),"
                       "COALESCE(@large.sum($total*2),0) AS wrapped",
                       where=f"{expr}>:minimum", order_by=f"{expr} DESC")
    assert q.fetch(scale=3, minimum=200, row_factory=tuple) == [(1, 300, 200, 200), (2, 210, 140, 140)]
    assert q.fetch(scale=2, minimum=150, row_factory=tuple) == [(1, 200, 200, 200)]
    simple = customer.query("@large.sum($total),@large.max(@vendor.id),@large.aggregate(avg(total))")
    assert [c["name"] for c in simple.columns] == [
        "_at_large_total_sum", "_at_large_at_vendor_id_max", "_at_large_total_avg"]
    invoice = db.table("app.invoice")
    assert invoice.query("@app_line_invoice_id.sum($qty)").columns[0]["name"] == "_at_app_line_invoice_id_qty_sum"


def test_relation_name_collisions(db):
    t = db.table("app.customer")
    for columns in ("@large.sum($total),@large.aggregate(sum($total))",
                    "@large.exists($total>20),@large.exists($total>40)",
                    '@large.count(),$id AS "_at_large_count"',
                    "$id AS _AT_LARGE_COUNT,@large.count()",
                    "@large.@($total>10).id,@large.@($total>20).id"):
        with pytest.raises(ValueError, match="explicit AS"):
            t.query(columns).compiled
    q = t.query("$id AS _at_large_count,@large.count() AS n", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 1), (2, 1), (3, 0), (4, 0)]


def test_relation_name_does_not_shadow_projected_input(db):
    t = db.table("app.customer")
    base = t.query("$id AS _region_id_name,$region_id")
    q = base.query("$_region_id_name,@region_id.name", order_by="$_region_id_name")
    assert [c["name"] for c in q.columns] == ["_region_id_name", "_at_region_id_name"]
    assert q.fetch(row_factory=tuple) == [(1, "West"), (2, "East"), (3, "West"), (4, None)]


def test_long_names_reorder_and_reuse(db):
    t = db.table("app.customer")
    step = "@app_invoice_who.@max($total).@app_line_invoice_id.@max($qty)."
    full = "_at_app_invoice_who_at_max_total_at_app_line_invoice_id_at_max_qty_"
    prefix = full[:60]
    first = step + "id"
    second = step + "qty"
    for pair, numbers in [([first, second], ["02", "03"]), ([second, first], ["03", "02"])]:
        q = t.query(",".join([*pair, f"$id AS {prefix}_01"]))
        assert [c["name"] for c in q.columns] == [prefix + "_" + n for n in numbers + ["01"]]
        outer = q.query(f"${prefix}_01,${prefix}_02,${prefix}_03", order_by=f"${prefix}_01")
        assert outer.fetch(row_factory=tuple) == [(1, 100, 5), (2, 102, 7), (3, 105, 4), (4, None, None)]


@pytest.mark.parametrize("path,field", [("@recent", "quantity"), ("@pairs", "units")])
def test_shared_collection(db, path, field):
    import json

    value = f"${field}"
    has_json = db.adapter.dialect not in ("mysql", "mssql")
    flag = f"{path}.exists({value}>:floor)"
    columns = (f"$id,{path}.count() AS n,{path}.sum({value}) AS units,{path}.exists() AS any_rows,"
               f"{flag} AS hit,{path}.@max({value}).id AS winner,{path}.@min({value}).id AS smallest,"
               f"{path}.@max({value}).{field} AS peak")
    if has_json:
        columns += f",{path}.aggregate(to_json($id,{value} AS qty) AS details)"
    q = db.table("app.customer").query(columns, where=f"{flag} OR $id<>2", order_by=f"$id,{flag} DESC")
    sql = q.sqltext.upper()
    if db.adapter.dialect == "sqlite":
        assert sql.count('."__ASQ_RANK" <= 2') == 1
    elif db.adapter.dialect == "mssql":
        assert sql.count("TOP 2") + sql.count("TOP (2)") == 1
    else:
        assert sql.count("LIMIT 2") == 1
    rows = q.fetch(floor=6, row_factory=tuple)
    assert [r[:8] for r in rows] == [(1, 2, 4, True, False, 3, 2, 3), (2, 2, 10, True, True, 5, 4, 8),
                                    (3, 1, 5, True, False, 6, 6, 5), (4, 0, None, False, False, None, None, None)]
    if has_json:
        details = [json.loads(r[8]) if isinstance(r[8], str) else r[8] for r in rows]
        assert details == [[{"id": 3, "qty": 3}, {"id": 2, "qty": 1}],
                           [{"id": 5, "qty": 8}, {"id": 4, "qty": 2}], [{"id": 6, "qty": 5}], []]
    assert [r[0] for r in q.fetch(floor=9, row_factory=tuple)] == [1, 3, 4]


def test_shared_collection_orders(db):
    import json

    t = db.table("app.customer")
    columns = ("$id,@products.count() AS n,@products.exists($units>:floor) AS hit,"
               "@products.@($units>:floor,order_by=$revenue DESC).product_id AS winner")
    has_json = db.adapter.dialect not in ("mysql", "mssql")
    if has_json:
        columns += (",@products.aggregate(order_by='$units DESC', to_json($product_id) AS most),"
                    "@products.aggregate(order_by='$units ASC', to_json($product_id) AS least)")
    q = t.query(columns, where="$id=1")
    row, = q.fetch(floor=5, row_factory=tuple)
    assert row[:4] == (1, 2, True, 1)
    if has_json:
        most, least = [json.loads(v) if isinstance(v, str) else v for v in row[4:]]
        assert most == [{"product_id": 1}, {"product_id": 2}]
        assert least == most[::-1]
    row, = q.fetch(floor=40, row_factory=tuple)
    assert row[:4] == (1, 2, False, None)
    assert q.sqltext.upper().count("SUM(") == 2


def test_shared_collection_projected_key(db):
    t = db.table("app.customer")
    q = t.query("$id,@leaders.count() AS n,@leaders.@max($revenue).@product_id.description AS best,"
                "@leaders.@min($revenue).@product_id.description AS worst", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, "Book", "Pen"), (2, 2, "Pen", "Pen"),
                                          (3, 1, "Book", "Book"), (4, 0, None, None)]


def test_limited_collection(db):
    t = db.table("app.customer")
    q = t.query("$id,@recent.aggregate(count() AS n,sum($tot_price) AS amount),@recent.max($quantity) AS qty",
                where="@recent.count()>=:minimum", order_by="$id,@recent.sum($tot_price)")
    assert q.fetch(minimum=0, row_factory=tuple) == [(1, 2, 125, 3), (2, 2, 70, 8), (3, 1, 20, 5), (4, 0, None, None)]
    assert q.fetch(minimum=2, row_factory=tuple) == [(1, 2, 125, 3), (2, 2, 70, 8)]
    assert q.sqltext.upper().count("SUM(") == 1
    assert q.sqltext.upper().count("COUNT(") == 1
    assert q.sqltext.upper().count("DESC") == 1


def test_limited_collection_predicate(db):
    q = db.table("app.customer").query("$id", where="@recent.exists($quantity>:floor)", order_by="$id")
    assert q.fetch(floor=6, row_factory=tuple) == [(2,)]


def test_limited_collection_choice(db):
    q = db.table("app.customer").query("$id,@recent.@max($quantity).id AS winner,"
                                      "@recent.@max($quantity).quantity AS qty", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 3, 3), (2, 5, 8), (3, 6, 5), (4, None, None)]


def test_limited_collection_group_choice(db):
    q = db.table("app.customer").query("$id,@pairs.@max($units).id AS winner,@pairs.sum($units) AS qty",
                                      order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 3, 4), (2, 5, 10), (3, 6, 5), (4, None, None)]


def test_limited_collection_inverse(db):
    t = db.table("app.customer")
    q = t.query("$id,@newest.count() AS n,@newest.sum($total) AS amount", order_by="$id", limit=2)
    assert q.fetch(floor=60, row_factory=tuple) == [(1, 1, 100), (2, 1, 70)]
    assert q.fetch(floor=10, row_factory=tuple) == [(1, 2, 150), (2, 1, 70)]


def test_limited_collection_rebind(db):
    t = db.table("app.customer")
    q = t.query("$id,@recent.sum($quantity * :factor) AS weighted", where="$id=1")
    assert q.fetch(factor=3, row_factory=tuple) == [(1, 12)]
    assert q.fetch(factor=7, row_factory=tuple) == [(1, 28)]


def test_limited_collection_composite(db):
    q = db.table("app.office").query("$org_id,$office_no,@recent_sales.count() AS n,"
                                     "@recent_sales.sum($amount) AS amount", order_by="$org_id,$office_no")
    assert q.fetch(row_factory=tuple) == [(1, 1, 1, 100), (1, 2, 2, 55), (2, 1, 1, 80), (2, 2, 0, None)]


def test_limited_collection_json(db):
    import json

    t = db.table("app.customer")
    columns = "$id,@recent.aggregate(to_json($id,$quantity) AS details)"
    if db.adapter.dialect in ("mysql", "mssql"):
        with pytest.raises(UnsupportedFeatureError):
            t.query(columns).fetch()
        return
    q = t.query(columns, order_by="$id")
    rows = q.fetch(row_factory=tuple)
    details = [json.loads(value) if isinstance(value, str) else value for _, value in rows]
    assert details == [[{"id": 3, "quantity": 3}, {"id": 2, "quantity": 1}],
                       [{"id": 5, "quantity": 8}, {"id": 4, "quantity": 2}],
                       [{"id": 6, "quantity": 5}], []]


def test_limited_collection_groups(db):
    q = db.table("app.customer").query("$id,@leaders.count() AS n,@leaders.sum($revenue) AS amount", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, 225), (2, 2, 70), (3, 1, 20), (4, 0, None)]


def test_query_top_product(db):
    t = db.table("app.customer")
    q = t.query("$id,@top_product.product_id AS product,@top_product.units AS units,"
                "@top_product.revenue AS revenue,@top_product.@product_id.description AS description",
                where="(@top_product.revenue>=:minimum OR @top_product.product_id IS NULL)",
                order_by="@top_product.revenue DESC,$id")
    assert q.sqltext.count("GROUP BY") == 1
    assert q.sqltext.count("SUM(") == 2
    assert sorted(q.fetch(minimum=0, row_factory=tuple)) == [
        (1, 2, 4, 125, "Book"), (2, 1, 8, 35, "Pen"), (3, 2, 5, 20, "Book"),
        (4, None, None, None, None)]
    assert q.count(minimum=50) == 2


def test_query_inherited_inline(db):
    t = db.table("app.invoice")
    top = "@item_totals.@(order_by=$revenue DESC)"
    q = t.query(f"$id,{top}.product_id AS product,{top}.units AS units", order_by="$id")
    # SQLite ranks the grouped rows within each owner instead of regrouping.
    assert q.sqltext.count("GROUP BY") == 1
    if db.adapter.dialect == "sqlite":
        assert q.sqltext.count("ROW_NUMBER() OVER (PARTITION BY") == 1
    assert q.sqltext.count("SUM(") == 2
    assert q.fetch(row_factory=tuple) == [(10, 1, 30), (11, 2, 3), (12, 1, 8), (13, None, None), (14, 2, 5)]


def test_query_collection(db):
    t = db.table("app.customer")
    q = t.query("$id,@products.count() AS n,@products.sum($revenue) AS amount", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, 225), (2, 2, 70), (3, 1, 20), (4, 0, None)]


def test_query_top_product_cte_and_key_navigation(db):
    t = db.table("app.customer")
    first = t.query("$id AS client", where="$id<=2")
    second = t.query("$id", where="$id>=2")
    owners = (first | second).cte("owners")
    chosen = owners.query("$client,@top_product.product_id AS winner,@top_product.units AS units")
    q = chosen.cte("chosen").query("$client,@winner.description AS item,$units", order_by="$client")
    assert q.fetch(row_factory=tuple) == [
        (1, "Book", 4), (2, "Pen", 8), (2, "Pen", 8), (3, "Book", 5), (4, None, None)]
    assert q.sqltext.count("GROUP BY") == 1


def test_query_choices_bindings_and_having(db):
    t = db.table("app.customer")
    q = t.query("$id,@top_low.product_id AS a,@top_high.product_id AS b,"
                "@top_low.units AS n", where="$id=1")
    assert q.sqltext.count("GROUP BY") == 2
    assert q.fetch(low=0, high=1, floor=10, row_factory=tuple) == [(1, 2, 1, 4)]
    assert q.fetch(low=1, high=0, floor=110, row_factory=tuple) == [(1, None, 2, None)]


def test_query_named_collection_choice(db):
    t = db.table("app.customer")
    pick = "@products.@($revenue>:floor,order_by=$units DESC)"
    q = t.query(f"$id,{pick}.product_id AS product,{pick}.units AS units", order_by="$id")
    # SQLite ranks the grouped rows within each owner instead of regrouping.
    assert q.sqltext.count("GROUP BY") == 1
    if db.adapter.dialect == "sqlite":
        assert q.sqltext.count("ROW_NUMBER() OVER (PARTITION BY") == 1
    assert q.sqltext.count("SUM(") == 2
    assert q.fetch(floor=25, row_factory=tuple) == [
        (1, 1, 30), (2, 1, 8), (3, None, None), (4, None, None)]


def test_query_projection_rejects_unexposed_fields(db):
    t = db.table("app.customer")
    for expression in ("@top_product.quantity", "@top_product.@units.description"):
        with pytest.raises(ValueError, match="exposed|projected relation"):
            t.query(expression).compiled


def test_query_post_group_owner_condition(db):
    t = db.table("app.customer")
    q = t.query("$id,@qualified_product.revenue AS revenue", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 125), (2, 35), (3, None), (4, None)]


def test_query_inline_condition_on_group(db):
    pick = "@products.@($revenue>#THIS.id*15, order_by=$revenue DESC)"
    q = db.table("app.customer").query(f"$id,{pick}.revenue AS amount", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 125), (2, 35), (3, None), (4, None)]


def test_query_choice_requires_valid_group_keys(db):
    t = db.table("app.invoice")
    for i in range(2):
        pick = f"@bad_group_{i}"
        with pytest.raises(ValueError, match="group_by key|group key"):
            t.query(f"{pick}.units AS qty").compiled


def test_query_projected_table(db):
    t = db.table("app.customer")
    q = t.query("$id,@projected.doubled AS amount,@projected.@supplier.name AS supplier", order_by="$id")
    assert q.fetch(minimum=30, row_factory=tuple) == [
        (1, 200, "Vendor"), (2, 140, "Vendor"), (3, None, None), (4, None, None)]
    assert q.fetch(minimum=80, row_factory=tuple)[1] == (2, None, None)
    assert t.query("$id", where="@products.exists($revenue>:threshold)",
                   order_by="$id").fetch(threshold=30, row_factory=tuple) == [(1,), (2,)]


def test_query_grouped_relation_path_and_alias(db):
    t = db.table("app.customer")
    pick = "@top_supplier"
    q = t.query(f"$id,{pick}.@supplier.name AS item,{pick}.amount AS amount", order_by="$id")
    assert q.sqltext.count("GROUP BY") == 1
    assert q.fetch(row_factory=tuple) == [(1, "Vendor", 155), (2, "Vendor", 70),
                                         (3, None, 20), (4, None, None)]


def choice_count(db, query):
    marker = {"mssql": "OUTER APPLY", "sqlite": "LIMIT 1"}.get(db.adapter.dialect, "LEFT JOIN LATERAL")
    return query.sqltext.count(marker)


def test_one_virtual_and_inline_share_a_row(db):
    t = db.table("app.customer")
    choice = "@app_invoice_who.@(order_by=$total DESC)"
    q = t.query(f"$id,@best.id AS chosen,{choice}.total AS amount,"
                "@app_invoice_who.@max($total).id AS same_id",
                where=f"({choice}.total>:minimum OR @best.id IS NULL)", order_by="@best.id DESC,$id")
    assert choice_count(db, q) == 1
    assert sorted(q.fetch(minimum=30, row_factory=tuple)) == [
        (1, 10, 100, 10), (2, 12, 70, 12), (4, None, None, None)]
    assert q.count(minimum=70) == 2
    assert q.fetch(minimum=110, row_factory=tuple) == [(4, None, None, None)]


def test_one_filtered_chain_and_outer_reads(db):
    t = db.table("app.customer").query("$id").cte("customers")
    pick = "@app_invoice_who.@($total>:floor, order_by=$id DESC)"
    q = t.query(f"$id,@paid.id AS chosen,{pick}.total AS amount,"
                f"{pick}.@app_line_invoice_id.@(order_by=$qty DESC).id AS line_id",
                order_by="$id")
    assert choice_count(db, q) == 2
    assert q.fetch(floor=30, row_factory=tuple) == [
        (1, 11, 50, None), (2, 12, 70, 102), (3, None, None, None), (4, None, None, None)]
    assert q.fetch(floor=80, row_factory=tuple)[0] == (1, 10, 100, 100)


def test_one_direct_and_implicit_key(db):
    t = db.table("app.customer")
    q = t.query("$id,@specific.total AS chosen,@app_invoice_who.@().id AS earliest,"
                "@app_invoice_who.@(order_by=$total DESC).id AS highest",
                order_by="$id")
    assert q.fetch(wanted=11, row_factory=tuple) == [
        (1, 50, 10, 10), (2, None, 12, 12), (3, None, 14, 14), (4, None, None, None)]


def test_chain_named_choices_and_forward_path(db):
    t = db.table("app.customer")
    q = t.query("$id,@best.@biggest.id AS line_id,"
                "@app_invoice_who.@max($total).@app_line_invoice_id.@max($qty).qty AS units",
                order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 100, 5), (2, 102, 7), (3, 105, 4), (4, None, None)]
    assert choice_count(db, q) == 2
    forward = db.table("app.invoice").query("$id,@who.@best.id AS chosen", order_by="$id")
    assert forward.fetch(row_factory=tuple) == [(10, 10), (11, 10), (12, 12), (13, None), (14, 14)]


def test_choice_composite_target_and_nulls(db):
    t = db.table("app.office")
    q = t.query("$org_id,$office_no,@branches.@min($cutoff).office_no AS branch", order_by="$org_id,$office_no")
    assert q.fetch(row_factory=tuple) == [(1, 1, 2), (1, 2, None), (2, 1, 2), (2, 2, None)]
    t = db.table("app.customer")
    q = t.query("$id,@app_invoice_who.@min(NULLIF($total,100)).id AS lo,"
                "@app_invoice_who.@max(NULLIF($total,100)).id AS hi", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 11, 11), (2, 12, 12), (3, 14, 14), (4, None, None)]


def test_choice_mixed_order_and_parameters(db):
    t = db.table("app.customer")
    q = t.query("$id,@app_invoice_who.@max(@vendor.name,$total ASC).id AS lo,"
                "@app_invoice_who.@min($total * 0, $id DESC).id AS hi,"
                "@app_invoice_who.@($total>:low,order_by=$id DESC).id AS a,"
                "@app_invoice_who.@($total>:high,order_by=$id DESC).id AS b",
                where="$id=1")
    # Four distinct choices need four ordered reads. None can share a winner.
    sql = q.sqltext.upper()
    assert sql.count("ORDER BY") == 4
    assert sql.count("TOP (1)" if db.adapter.dialect == "mssql" else "LIMIT 1") == 4
    assert q.fetch(low=40, high=80, row_factory=tuple) == [(1, 10, 11, 11, 10)]
    assert q.fetch(low=80, high=40, row_factory=tuple) == [(1, 10, 11, 10, 11)]


@pytest.mark.parametrize("selector", ["@max($id)", "@max($id,$total)"])
def test_ordered_child_in_base_query(db, selector):
    customer = db.table("app.customer")
    choice = f"@app_invoice_who.{selector}"
    q = customer.query(f"$id, {choice}.total AS amount", order_by="$id")
    assert [tuple(r) for r in q.fetch()] == [(1, 50), (2, 70), (3, 20), (4, None)]
    assert q.count() == 4
    outer = q.query("$id", where="$amount>:minimum", order_by="$id")
    assert [r["id"] for r in outer.fetch(minimum=30)] == [1, 2]
    assert [r["id"] for r in outer.fetch(minimum=60)] == [2]
    derived = q.query(f"$id, {choice}.id AS child", order_by="$id")
    assert derived.fetch(row_factory=tuple) == [(1, 11), (2, 12), (3, 14), (4, None)]
    nested = customer.query(
        "$id", where="@app_invoice_who.exists(@app_line_invoice_id.@max($qty).qty>:minimum)",
        order_by="$id")
    assert [r["id"] for r in nested.fetch(minimum=4)] == [1, 2]


def test_cte_chain_projects_real_keys_and_virtual_relations(db):
    customer = db.table("app.customer")
    first = customer.query("$id AS client, $region_id AS region", where="$id>=:start", start=1)
    named = first.cte("eligible")
    chain = named.query("$client, @region.name AS zone, @large.count() AS n",
                        where="@app_invoice_who.exists($total>:minimum)").cte("ranked")
    q = chain.query("$client,$zone,$n,@large.sum($total) AS billed",
                    order_by="@app_invoice_who.max($total) DESC, $client")
    assert q.fetch(row_factory=tuple, minimum=40) == [(1, "West", 1, 100), (2, "East", 1, 70)]
    assert q.count(start=2, minimum=15) == 2
    assert q.fetch(row_factory=tuple, start=3, minimum=10) == [(3, "West", 0, None)]
    assert not first.sqltext.startswith("WITH ")
    assert named.count() == 4
    assert len(named.fetch()) == 4
    regional = named.query("$client, @regional.count() AS n", order_by="$client")
    assert regional.fetch(row_factory=tuple) == [(1, 2), (2, 1), (3, 1), (4, 0)]


def test_cte_reuse_and_identity(db):
    customer = db.table("app.customer")
    source = customer.query("$id", where="$id>=:minimum", minimum=1)
    common = source.cte("eligible")
    q = (common.query("$id", where="$id<:stop", stop=3) |
         common.query("$id", where="$id>=:stop", stop=3)).query(
             "$id,@app_invoice_who.count() AS n", order_by="$id")
    assert q.sqltext.lower().count("eligible") == 3
    assert q.fetch(row_factory=tuple, minimum=2, stop=4) == [(2, 1), (3, 1), (4, 0)]
    assert q.count(minimum=3) == 2
    assert len(q.compiled.parameter_targets["minimum"]) == 1
    assert len(q.compiled.parameter_targets["stop"]) == 2
    with pytest.raises(ValueError, match="Duplicate CTE"):
        (common | source.cte("eligible")).compiled
    with pytest.raises(ValueError, match="Duplicate CTE"):
        common.query().cte("eligible").compiled
    for name in ("", "x; DROP", "x.y", "two words", "a:b"):
        with pytest.raises(ValueError, match="CTE"):
            source.cte(name)
    with pytest.raises(TypeError, match="materialized"):
        source.cte("named", materialized="yes")


def test_cte_requires_proven_owner(db):
    customer = db.table("app.customer")
    other = db.table("app.supplier")
    for base in (customer.query("$name"), customer.query("0 AS id"),
                 customer.query("$id") | other.query("$id")):
        with pytest.raises(UnsupportedFeatureError, match="primary key"):
            base.cte("anonymous").query("@app_invoice_who.count() AS n").compiled
    with pytest.raises(ValueError, match="region_id"):
        customer.query("$id").cte("missing").query("@regional.count() AS n").compiled


@pytest.mark.parametrize("flag", [True, False, None])
def test_cte_materialization_and_limit(db, flag):
    customer = db.table("app.customer")
    named = customer.query("$id,$name", where="@app_invoice_who.count()=1").cte(
        "single", materialized=flag)
    q = named.query("$id,@app_invoice_who.max($total) AS peak",
                    where="@app_invoice_who.max($total)>:floor", floor=10,
                    order_by="@app_invoice_who.max($total) DESC, $id", limit=1)
    if flag is not None and db.adapter.dialect in ("mssql", "mysql"):
        with pytest.raises(UnsupportedFeatureError, match="materialization"):
            q.compiled
        return
    assert q.fetch(row_factory=tuple) == [(2, 70)]
    assert q.count(floor=80) == 0
    assert q.sqltext.startswith("WITH ")
    assert (" MATERIALIZED " in q.sqltext) == (flag is not None)
    assert (" NOT MATERIALIZED " in q.sqltext) == (flag is False)


def test_cte_explicit_page_and_projected_order(db):
    customer = db.table("app.customer")
    first = customer.query("$id AS client", order_by="$id", limit=3).cte("page")
    q = first.query("$client, @large.max($total) AS peak",
                    where="@large.exists()", order_by="$peak DESC, $client")
    assert q.fetch(row_factory=tuple) == [(1, 100), (2, 70)]
    assert q.fetchRecord()["client"] == 1
    page = first.query("$client, @app_invoice_who.sum($total) AS total",
                       order_by="$client", limit=1, offset=1)
    assert page.fetch(row_factory=tuple) == [(2, 70)]
    agg = first.query("$client, @large.aggregate(count() AS n, sum($total) AS amount)",
                      order_by="$client")
    assert agg.fetch(row_factory=tuple) == [(1, 1, 100), (2, 1, 70), (3, 0, None)]
    choice = first.query("$client,@large.@max($total).id AS best", order_by="$client")
    assert choice.fetch(row_factory=tuple) == [(1, 10), (2, 12), (3, None)]


def test_cte_shared_collection_binding_and_branch_aliases(db):
    customer = db.table("app.customer")
    shared = customer.query("$id", where="$id IN :ids", ids=[1]).cte("filtered")
    combined = (shared.query("$id AS client") | shared.query("$id AS other")).cte("both_lists")
    q = combined.query("$client, @app_invoice_who.count() AS n", order_by="$client")
    plan = q.compiled
    assert q.count(ids=[]) == 0
    assert q.fetch(row_factory=tuple, ids=[1, 4]) == [(1, 2), (1, 2), (4, 0), (4, 0)]
    assert q.compiled is plan


def test_cte_forward_then_inverse_and_virtual(db):
    accounts = db.table("app.invoice").query("$who AS ref", distinct=True).cte("accounts")
    q = accounts.query(
        "$ref, @ref.name AS person, @ref.@app_invoice_who.count() AS n, "
        "@ref.@large.sum($total) AS amount",
        where="@ref.@app_invoice_who.exists()", order_by="$ref",
    )
    assert q.fetch(row_factory=tuple) == [(1, "Ada", 2, 100), (2, "Bea", 1, 70), (3, "Cal", 1, None)]
    assert q.sqltext.count(db.adapter.adaptSqlName("customer") + " AS ") == 1


def test_dependency_scopes_and_late_bindings(db):
    t = db.table("app.customer")
    q = t.query("$id,@payments.sum($amount) AS total",
                where="@payments.exists($amount>:floor)",
                order_by="@payments.sum($amount) DESC,$id", limit=2)
    deps = q.compiled.dependencies
    assert deps.source == "app.customer" and deps.limit == 2
    assert deps.uses("@payments") == ("select", "where", "order_by")
    assert deps.uses("id") == ("select", "order_by")
    measure = deps.clause("select").references[1]
    assert measure.many[0].operation == "sum" and measure.many[0].inputs == ("amount",)
    assert measure.children[0].source == "app.payment"
    assert measure.children[0].outer_paths == ("id",)
    test, = deps.clause("where").references
    assert test.many[0].operation == "exists"
    assert test.children[0].kind == "exists"
    assert test.children[0].clause("where").parameters == ("floor",)
    assert q.fetch(floor=30, row_factory=tuple) == [(1, 120), (3, 50)]
    assert q.fetch(floor=60, row_factory=tuple) == [(1, 120)]
    assert q.compiled.dependencies is deps


def test_dependency_collection_limit_is_per_owner(db):
    t = db.table("app.customer")
    q = t.query("$id,@latest_pair.aggregate(count() AS n,sum($amount) AS total)",
                order_by="$name,$id", limit=3)
    deps = q.compiled.dependencies
    assert deps.uses("@latest_pair") == ("select",)
    assert deps.limit == 3 and deps.uses("name") == ("order_by",)
    _, count, total = deps.clause("select").references
    assert count.fields == total.fields and count.fields[0].name == "id"
    assert total.many[0].limit_per_owner == 2
    assert total.children == count.children and total.children[0].limit == 2
    assert total.children[0].uses("id") == ("order_by",)
    assert fetched(q) == [(1, 2, 90), (2, 1, 40), (3, 1, 50)]


def test_dependency_group_and_formula(db):
    t = db.table("app.payment")
    q = t.query("$year_copy,COUNT(*) AS n", group_by="$year_copy",
                having="COUNT($amount)>:minimum", order_by="$year_copy")
    deps = q.compiled.dependencies
    assert deps.uses("year_copy") == ("select", "group_by", "order_by")
    year, = deps.clause("select").references
    assert not year.opaque and [f.name for f in year.fields] == ["paid_on"]
    assert deps.uses("amount") == ("having",)
    assert deps.clause("having").parameters == ("minimum",)
    assert q.fetch(minimum=1, row_factory=tuple) == [(2022, 2)]


def test_dependency_composition_keeps_set_operands_separate(db):
    t = db.table("app.customer")
    left = t.query("$id", where="$id<=:a")
    right = t.query("$id", where="$id>:b")
    q = (left | right).cte("both_sides").query("$id", order_by="$id", limit=2)
    deps = q.compiled.dependencies
    assert deps.limit == 2 and deps.uses("id") == ("select", "order_by")
    union, = deps.inputs
    assert union.source == "UNION ALL"
    assert [s.clause("where").parameters for s in union.inputs] == [("a",), ("b",)]
    assert all(s.limit is None for s in union.inputs)
    assert q.fetch(a=1, b=2, row_factory=tuple) == [(1,), (3,)]


def test_live_relation_predicate_rebind_and_restore(db):
    invoice = db.table("app.invoice")
    customer = db.table("app.customer")
    node = db.model.relations.get_node("app.invoice.@who")
    source = db.config.builder.source.to_tytx()

    def names(**params):
        query = invoice.query("$id,@who.name AS person", order_by="$id", **params)
        return query.fetch(row_factory=tuple)

    original = [(10, "Ada"), (11, "Ada"), (12, "Bea"), (13, None), (14, "Cal")]
    assert names() == original  # populate the native table cache first
    try:
        node.attr["cnd"] = "$who=@who.id AND $total>:minimum"
        assert names(minimum=60) == [(10, "Ada"), (11, None), (12, "Bea"), (13, None), (14, None)]
        assert names(minimum=90) == [(10, "Ada"), (11, None), (12, None), (13, None), (14, None)]
        # The invoice predicate belongs to the forward traversal only.
        assert customer.query("$id,@app_invoice_who.sum($total) AS amount", order_by="$id").fetch(
            row_factory=tuple) == [(1, 150), (2, 70), (3, 20), (4, None)]
        node.set_attr(join_on="$who=@who.id AND $total<:minimum")
        assert names(minimum=60) == [(10, None), (11, "Ada"), (12, None), (13, None), (14, "Cal")]
        # Replacing the mapping with identical content emits no Bag event.
        node.set_attr(join_on="$who=@who.id AND $total<:minimum")
        del node.attr["join_on"]
        assert names(minimum=0) == original
        del node.attr["cnd"]
        node.attr["between"] = "$total;@who.id;@who.id"
        assert names() == [(i, None) for i in range(10, 15)]
    finally:
        for key in ("join_on", "cnd", "between"):
            node.attr.pop(key, None)
    assert names() == original
    assert db.config.builder.source.to_tytx() == source


@pytest.mark.parametrize("key", ["join_on", "cnd", "between"])
def test_live_relation_inverse_refuses_custom_aggregate(db, key):
    node = db.model.relations.get_node("app.customer.@app_invoice_who")
    table = db.table("app.customer")

    def query():
        return table.query("$id,@app_invoice_who.aggregate(sum($total) AS amount)", order_by="$id")

    expected = [(1, 150), (2, 70), (3, 20), (4, None)]
    assert query().fetch(row_factory=tuple) == expected
    try:
        node.attr.update({key: "$total>0"})
        with pytest.raises(UnsupportedFeatureError, match=f"@app_invoice_who: aggregate on a relation with {key}="):
            query().compiled
        assert db.table("app.invoice").query("@who.name AS person", where="$id=10").fetch(
            row_factory=tuple) == [("Ada",)]
    finally:
        del node.attr[key]
    assert query().fetch(row_factory=tuple) == expected


def test_shared_collection_separates_limits_and_filters(db):
    """Reuse inside each slice without borrowing a row or a parameter from another."""
    t = db.table("app.customer")
    q = t.query("$id,@recent.count() AS nr,@recent.sum($quantity) AS amount,"
                "@newest.count() AS nf,@newest.sum($total) AS paid", order_by="$id")
    plan = q.compiled
    assert q.fetch(floor=60, row_factory=tuple) == [
        (1, 2, 4, 1, 100), (2, 2, 10, 1, 70), (3, 1, 5, 0, None), (4, 0, None, 0, None)]
    assert q.fetch(floor=10, row_factory=tuple)[:2] == [(1, 2, 4, 2, 150), (2, 2, 10, 1, 70)]
    assert q.compiled is plan
    assert "\x00" not in q.sqltext


def test_shared_collection_distinct_winner_criteria(db):
    """Identical values on the first fetch do not prove binding identity."""
    t = db.table("app.customer")
    q = t.query("$id,@top_low.product_id AS a,@top_high.product_id AS b,"
                "@top_low.units AS na,@top_high.units AS nb", where="$id=1")
    assert q.fetch(low=0, high=0, floor=10, row_factory=tuple) == [(1, 2, 2, 4, 4)]
    assert q.fetch(low=0, high=1, floor=10, row_factory=tuple) == [(1, 2, 1, 4, 30)]
    assert q.fetch(low=1, high=0, floor=110, row_factory=tuple) == [(1, None, 2, None, 4)]
    assert "\x00" not in q.sqltext


def test_shared_collection_integer_extremum_type(db):
    """The integer maximum of a limited collection keeps the Python driver contract."""
    q = db.table("app.customer").query(
        "$id,@recent.count() AS n,@recent.max($quantity) AS qty", order_by="$id")
    assert q.fetch(row_factory=tuple) == [(1, 2, 3), (2, 2, 8), (3, 1, 5), (4, 0, None)]
    if db.adapter.dialect == "mysql":
        from pymysql.constants import FIELD_TYPE

        with db._connection_state["connection"].cursor() as cur:
            cur.execute(q.sqltext, dict(q.sqlparams))
            assert cur.description[2][:2] == ("qty", FIELD_TYPE.LONGLONG)


def test_row_reuse_keeps_distinct_choices_and_rebinds(db):
    customer = db.table("app.customer")
    q = customer.query("$id,@best.id AS largest_id,@best.total AS largest_total,"
                       "@paid.id AS latest_id,@paid.total AS latest_total", order_by="$id")
    assert q.fetch(floor=30, row_factory=tuple) == [
        (1, 10, 100, 11, 50), (2, 12, 70, 12, 70),
        (3, 14, 20, None, None), (4, None, None, None, None)]
    assert q.fetch(floor=80, row_factory=tuple) == [
        (1, 10, 100, 10, 100), (2, 12, 70, None, None),
        (3, 14, 20, None, None), (4, None, None, None, None)]


def test_pivot_ignores_overflow_outside_owner_set(request):
    for db in _database(request, "sqlite"):
        db.execute("INSERT INTO payment (id,who,paid_on,amount) VALUES "
                   "(901,999,'2022-01-01',9223372036854775807),(902,999,'2022-02-01',1)").close()
        customers = db.table("app.customer")
        columns = ("$id,@payments.aggregate(count() AS n,sum($amount) AS total,"
                   "pivot=(EXTRACT(YEAR FROM $paid_on),[2022:2023]))")
        q = customers.query(columns, order_by="$id")
        assert q.fetch(row_factory=tuple) == [(1, 2, 30), (2, 0, None), (3, 0, None), (4, 0, None)]
        db.execute("UPDATE payment SET who=4 WHERE who=999").close()
        assert customers.query(columns, where="$id=1").fetch(row_factory=tuple) == [(1, 2, 30)]


def test_local_constants_are_independent_of_public_floor(db):
    q = db.table("app.customer").query(
        "$id,$count_lower,$count_equivalent,$count_higher", where="$id=:floor", floor=1, order_by="$id")
    plan = q.compiled
    assert q.fetch(row_factory=tuple) == [(1, 2, 2, 1)]
    assert q.fetch(floor=2, row_factory=tuple) == [(2, 1, 1, 0)]
    assert q.fetch(floor=4, row_factory=tuple) == [(4, 0, 0, 0)]
    assert q.compiled is plan
    if db.adapter.dialect == "postgres":
        assert q.sqltext.upper().count("COUNT(*)") == 2
