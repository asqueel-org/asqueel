"""Compare PostgreSQL reuse with the correlated plan on difficult inputs."""

from contextlib import contextmanager
from uuid import uuid4

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn

pytestmark = pytest.mark.postgresql


@contextmanager
def sandbox(text=False, *, read_compiler="rust"):
    config = SqlDatabaseConfig()
    root = config.source.db("case", implementation="postgres")
    root.connection("main", dsn=postgres_dsn())
    pkg = root.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    client = pkg.table("client", pkey="id")
    client.column("id", dtype="T" if text else "I")
    lookup = pkg.table("lookup", pkey="id")
    lookup.column("id", dtype="L")
    lookup.column("label", dtype="T")
    client.column("ref", dtype="R").relation("app.lookup.id", relation_name="clients")
    detail = pkg.table("detail", pkey="id")
    detail.column("cid", dtype="T" if text else "I")
    for key in ("id", "product", "score"):
        detail.column(key, dtype="I")
    detail.column("amount", dtype="N")
    line = pkg.table("line", pkey="id")
    line.column("detail_id", dtype="I").relation("app.detail.id", relation_name="lines")
    for key in ("id", "product", "amount"):
        line.column(key, dtype="I")
    for name, expr in [("n", "COUNT(*)"), ("s", "SUM($amount)")]:
        client.formulaColumn(
            name,
            dtype="L" if name == "n" else "N",
            select=dict(table="app.detail", where="$cid=#THIS.id", columns=expr),
        )
    for key in ("id", "product"):
        client.formulaColumn(
            "best_" + key,
            dtype="I",
            select=dict(
                table="app.line",
                where="@detail_id.cid=#THIS.id",
                columns="$" + key,
                group_by="$" + key,
                order_by="SUM($amount) DESC, $" + key,
                limit=1,
            ),
        )
    client.formulaColumn(
        "best",
        dtype="I",
        select=dict(
            table="app.detail",
            where="$cid=#THIS.id",
            columns="$product",
            group_by="$product",
            order_by="SUM($score) DESC, $product",
            limit=1,
        ),
    )
    client.formulaColumn(
        "sold",
        dtype="N",
        select=dict(
            table="app.detail",
            where="$cid=#THIS.id AND $product=#THIS.best",
            columns="SUM($amount)",
        ),
    )
    owner = AsqueelDb(config, read_compiler=read_compiler)
    db = owner.open()
    try:

        def execute(*statements):
            for sql in statements:
                db.execute(sql).close()

        yield db.table("app.client"), execute
    finally:
        db.rollback()
        owner.close()


def run(table, columns, strategy, **options):
    compiler = table.db.compiler
    compiler.extended_measures = strategy == "50"
    compiler.share_grouped_top = strategy == "74"
    query = table.query(columns, order_by="$id", **options)
    with table.db._connection_state["connection"].execute(
        query.sqltext, dict(query.sqlparams)
    ) as cur:
        return cur.fetchall(), [(d.name, d.type_code) for d in cur.description]


@pytest.mark.parametrize("strategy", ["50", "74"])
@pytest.mark.parametrize("child_type", ["text", "citext"])
def test_grouping_equality(strategy, child_type):
    with sandbox(text=True) as (t, execute):
        if child_type == "citext":
            schema = "test_asq_" + uuid4().hex
            execute(
                "SELECT pg_advisory_xact_lock(506074)",
                f"CREATE SCHEMA {schema}",
                f"CREATE EXTENSION IF NOT EXISTS citext WITH SCHEMA {schema}",
                f"SET LOCAL search_path={schema},public,pg_catalog",
            )
        execute(
            "CREATE TEMP TABLE client(id text primary key)",
            f"CREATE TEMP TABLE detail(id int primary key,cid {child_type},amount numeric)",
            "CREATE TEMP TABLE line(id int primary key,detail_id int references detail(id),product int,amount int)",
            "INSERT INTO client VALUES('abc'),('ABC')",
            "INSERT INTO detail VALUES(1,'abc',3),(2,'ABC',5)",
            "INSERT INTO line VALUES(1,1,100,3),(2,2,200,5)",
        )
        columns = (
            "$id,$n,$s"
            if strategy == "50"
            else "$id,$best_id,$best_product,$best_id+$best_product AS checkvalue"
        )
        expected = run(t, columns, None)
        assert sorted(expected[0]) == (
            [("ABC", 1, 5), ("abc", 1, 3)]
            if strategy == "50"
            else [("ABC", 2, 200, 202), ("abc", 1, 100, 101)]
        )
        assert run(t, columns, strategy) == expected


@pytest.mark.parametrize("strategy", ["50", "74"])
@pytest.mark.parametrize("kind", ["ordinary", "view", "overflow"])
def test_evaluate_selected_groups_only(strategy, kind):
    with sandbox() as (t, execute):
        execute(
            "CREATE TEMP TABLE client(id int primary key)",
            "INSERT INTO client VALUES (1)",
        )
        # #50: details without a client. #74: nonwinning product of client 1.
        cid = "NULL" if strategy == "50" else "1"
        if kind == "view":
            execute(
                "CREATE TEMP TABLE raw_detail(id int primary key,cid int REFERENCES client(id),product int,score int,quantity int)",
                "CREATE TEMP VIEW detail AS SELECT id,cid,product,score,100::numeric/quantity AS amount FROM raw_detail",
                f"INSERT INTO raw_detail VALUES(1,1,1,100,2),(2,{cid},2,1,0)",
            )
        else:
            amount = "9e131071" if kind == "overflow" else "4"
            execute(
                "CREATE TEMP TABLE detail(id int primary key,cid int REFERENCES client(id),product int,score int,amount numeric)",
                f"INSERT INTO detail VALUES(1,1,1,100,50),(2,{cid},2,1,{amount}),(3,{cid},2,1,{amount})",
            )
        columns = "$id,$n,$s" if strategy == "50" else "$id,$best,$sold"
        expected = run(t, columns, None)
        assert expected[0] == [(1, 1, 50)]
        assert run(t, columns, strategy) == expected


@pytest.mark.parametrize("ref_type", ["bigint", "double precision"])
def test_page_cardinality(ref_type):
    with sandbox() as (t, execute):
        execute(
            "CREATE TEMP TABLE lookup(id bigint PRIMARY KEY, label text)",
            f"CREATE TEMP TABLE client(id int primary key,ref {ref_type})",
            "CREATE TEMP TABLE detail(id int primary key,cid int REFERENCES client(id),amount numeric)",
            "INSERT INTO client VALUES(1,9007199254740992)",
            "INSERT INTO lookup VALUES (9007199254740992,'a'),(9007199254740993,'b')",
            "INSERT INTO detail VALUES(1,1,3)",
        )
        columns = "$id,$n,$s,@ref.label"
        expected = run(t, columns, None, limit=1)
        assert len(expected[0]) == 1
        actual = run(t, columns, "50", limit=1)
        # With a tie either label can win. The limit must hold regardless.
        assert len(actual[0]) == 1
        assert actual[1] == expected[1]


@pytest.mark.parametrize("read_compiler", ["rust_raw", "rust"])
@pytest.mark.parametrize("kind", ["view", "overflow"])
@pytest.mark.parametrize("scope", ["null", "orphan", "range", "page", "selected"])
def test_selected_group_boundary(read_compiler, kind, scope):
    """Use a separate SQL oracle. Python strategy flags do not disable native plans."""
    import psycopg

    with sandbox(read_compiler=read_compiler) as (t, execute):
        bad = {"null": "NULL", "orphan": "99", "range": "1", "page": "3", "selected": "2"}[scope]
        execute("CREATE TEMP TABLE client(id int primary key)",
                "INSERT INTO client VALUES (1),(2),(3),(4)")
        if kind == "view":
            error = psycopg.errors.DivisionByZero
            execute("CREATE TEMP TABLE raw_detail(id int primary key,cid int, quantity int)",
                    "CREATE TEMP VIEW detail AS SELECT id,cid,100::numeric/quantity AS amount FROM raw_detail",
                    f"INSERT INTO raw_detail VALUES(1,2,2),(2,{bad},0)")
        else:
            error = psycopg.errors.NumericValueOutOfRange
            execute("CREATE TEMP TABLE detail(id int primary key,cid int,amount numeric)",
                    f"INSERT INTO detail VALUES(1,2,50),(2,{bad},9e131071),(3,{bad},9e131071)")
        options = {}
        condition = limit = ""
        if scope == "range":
            options = {"where": "$id>=:start", "start": 2}
            condition = "WHERE c.id>=2"
        if scope == "page":
            options = {"limit": 2}
            limit = "LIMIT 2"
        oracle = f"""SELECT c.id,
            (SELECT COUNT(*) FROM detail d WHERE d.cid=c.id) AS n,
            (SELECT SUM(d.amount) FROM detail d WHERE d.cid=c.id) AS s
            FROM client c {condition} ORDER BY c.id {limit}"""
        query = t.query("$id,$n,$s", order_by="$id", **options)
        connection = t.db._connection_state["connection"]

        def read(sql, params):
            with connection.execute(sql, params) as cur:
                return cur.fetchall(), [(d.name, d.type_code) for d in cur.description]

        if scope == "selected":
            for sql, params in [(oracle, {}), (query.sqltext, dict(query.sqlparams))]:
                with pytest.raises(error), connection.transaction():
                    read(sql, params)
        else:
            expected = read(oracle, {})
            assert (2, 1, 50) in expected[0]
            assert all(row == (2, 1, 50) or row[1:] == (0, None) for row in expected[0])
            assert read(query.sqltext, dict(query.sqlparams)) == expected
        if scope in ("null", "orphan"):
            assert ("GROUP BY" in query.sqltext) == (read_compiler == "rust")
