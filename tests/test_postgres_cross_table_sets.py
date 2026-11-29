"""The SQL set compares the projected tuple; navigation uses proofs for all its inputs."""

from collections import Counter
from operator import add, and_, or_, sub

import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from tests.native_support import postgres_dsn

pytestmark = pytest.mark.postgresql
OPS = (add, or_, and_, sub)


def model():
    config = SqlDatabaseConfig()
    root = config.source.db("cross_sets", implementation="postgres")
    root.connection("main", dsn=postgres_dsn())
    pkg = root.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    region = pkg.table("region", pkey="id")
    region.column("id", dtype="I")
    region.column("name", dtype="T")
    for name in ("customer", "supplier"):
        tbl = pkg.table(name, pkey="id")
        tbl.column("id", dtype="I")
        tbl.column("code", dtype="I")
        tbl.column("region_id", dtype="I").relation("app.region.id")
        tbl.column("name", dtype="T")
    for name, main in (("invoice", "who"), ("payment", "payer")):
        tbl = pkg.table(name, pkey="id")
        tbl.column("id", dtype="I")
        tbl.attr["partition_" + main] = name + "_customer"
        tbl.column(main, dtype="I").relation("app.customer.id")
        tbl.column("other", dtype="I").relation("app.customer.id")
        tbl.column("vendor", dtype="I").relation("app.supplier.id")
        tbl.aliasColumn("customer_alias", relation_path="$" + main)
        tbl.aliasColumn("chosen_supplier", relation_path="$" + main).relation("app.supplier.id")
        tbl.column("bycode", dtype="I").relation("app.customer.code")
        tbl.column("plain", dtype="I")
        tbl.column("keyed", dtype="I").relation("app.customer.id", cnd="$plain = @keyed.code")
        tbl.column("mixed", dtype="I").relation("app.customer.id", cnd="$plain > @mixed.code")
        tbl.formulaColumn("calculated", sql_formula="$plain+0", dtype="I")
    owner = pkg.table("owner", pkey="pair")
    owner.column("part_a", dtype="L")
    owner.column("part_b", dtype="L")
    owner.column("name", dtype="T")
    owner.compositeColumn("pair", columns="part_a,part_b")
    for name, fields in (("left_pair", ("a", "b")), ("right_pair", ("x", "y"))):
        tbl = pkg.table(name, pkey="id")
        tbl.column("id", dtype="L")
        for f in fields:
            tbl.column(f, dtype="L")
        tbl.compositeColumn("ref", columns=",".join(fields)).relation("app.owner.pair")
    return config


@pytest.fixture(scope="module")
def app():
    dbroot = AsqueelDb(model())
    db = dbroot.session()
    statements = [
        "CREATE TEMP TABLE region(id integer, name text)",
        "INSERT INTO region VALUES (1,'West'),(2,'East')",
        "CREATE TEMP TABLE customer(id integer,code integer,region_id integer,name text)",
        "CREATE TEMP TABLE supplier (LIKE customer)",
        "INSERT INTO customer VALUES (1,11,1,'Ada'),(2,12,2,'Bea'),(3,13,1,'Cal')",
        "INSERT INTO supplier VALUES (1,11,2,'Vendor'),(2,12,1,'Firm')",
        "CREATE TEMP TABLE invoice(id integer,who integer,other integer,vendor integer,bycode integer,plain integer,keyed integer,mixed integer)",
        "CREATE TEMP TABLE payment(id integer,payer integer,other integer,vendor integer,bycode integer,plain integer,keyed integer,mixed integer)",
        "INSERT INTO invoice VALUES (1,1,2,1,11,11,0,0),(2,2,1,2,12,12,0,0),(3,NULL,3,NULL,NULL,NULL,NULL,NULL)",
        "INSERT INTO payment VALUES (11,2,1,2,12,12,0,0),(12,3,2,1,13,13,0,0),(13,NULL,NULL,NULL,NULL,NULL,NULL,NULL),(14,2,1,2,12,12,0,0)",
        "CREATE TEMP TABLE owner(part_a bigint, part_b bigint,name text)",
        "INSERT INTO owner VALUES (1,1,'Eleven'),(1,2,'Twelve'),(2,1,'Twenty-one')",
        "CREATE TEMP TABLE left_pair(id bigint, a bigint,b bigint)",
        "CREATE TEMP TABLE right_pair(id bigint,x bigint,y bigint)",
        "INSERT INTO left_pair VALUES (1,1,2),(2,2,1)",
        "INSERT INTO right_pair VALUES (3,1,1),(4,1,2)",
    ]
    try:
        for statement in statements:
            db.execute(statement).close()
        db.commit()
        yield dbroot, db
    finally:
        db.rollback()
        dbroot.close()


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        (add, [None, "Ada", "Bea", "Cal"]),
        (or_, [None, None, "Ada", "Bea", "Bea", "Bea", "Cal"]),
        (and_, [None, "Bea"]),
        (sub, ["Ada"]),
    ],
)
def test_all_sets_on_two_tables_keep_sql_row_semantics_and_common_fk(app, operator, expected):
    _, db = app
    a = db.table("app.invoice").query("$who AS contact", where="$id<=:n", n=3)
    b = db.table("app.payment").query("$payer AS differently_named", where="$id>:n", n=10)
    old = b.compiled
    both = operator(a, b)
    assert [field.name for field in both.compiled.columns] == ["contact"]
    q = both.query("@contact.name AS who")
    assert Counter(row["who"] for row in q.fetch()) == Counter(expected)
    assert q.sqltext.count('JOIN "pg_temp"."customer"') == 1
    assert b.compiled is old


def test_chained_renames_navigation_in_all_clauses_and_multihop(app):
    _, db = app
    a = db.table("app.invoice").query("$who AS fk")
    b = db.table("app.payment").query("$payer AS other_name")
    grouped = ((a | b) | a).query("$fk AS buyer", group_by="$fk")
    q = grouped.query(
        "@buyer.name AS who,@buyer.@region_id.name AS area",
        where="@buyer.name<>:excluded",
        excluded="Ada",
        order_by="@buyer.name DESC",
    )
    assert [tuple(row) for row in q.fetch()] == [("Cal", "West"), ("Bea", "East")]
    assert q.sqltext.count('JOIN "pg_temp"."customer"') == 1
    assert q.sqltext.count('JOIN "pg_temp"."region"') == 1


def test_independent_positions_of_same_left_foreign_key_need_distinct_joins(app):
    _, db = app
    a = db.table("app.invoice").query("$who AS payer,$who AS receiver", where="$id=1")
    b = db.table("app.payment").query("$payer AS p,$other AS r", where="$id=11")
    q = (a | b).query("@payer.name AS p,@receiver.name AS r", order_by="@payer.name")
    assert [tuple(row) for row in q.fetch()] == [("Ada", "Ada"), ("Bea", "Ada")]
    assert q.sqltext.count('JOIN "pg_temp"."customer"') == 2


@pytest.mark.parametrize("operator", OPS)
@pytest.mark.parametrize("field", ["$vendor", "$bycode", "$plain", "$calculated", "$other+0"])
def test_ambiguous_or_computed_fields_still_work_as_values(app, operator, field):
    _, db = app
    a = db.table("app.invoice").query("$who AS fk")
    b = db.table("app.payment").query(field + " AS different")
    inner = operator(a, b)
    # Postgres determines membership by the actual projected values, even if a
    # branch is empty or eliminated by EXCEPT/INTERSECT.
    assert inner.query("$fk").count() == inner.count()
    for q in ((inner | a), (a | inner), inner.query("$fk AS fk")):
        with pytest.raises(ValueError, match="unambiguous projected relation"):
            q.query("@fk.name").compiled


def test_identical_custom_predicate_requires_its_source_field(app):
    _, db = app
    left = db.table("app.invoice")
    right = db.table("app.payment")
    a = left.query("$keyed AS fk,$plain AS code", where="$id=1")
    b = right.query("$keyed AS ref,$plain AS target_code", where="$id=11")
    q = (
        (a | b)
        .query("$fk AS customer,$code AS key")
        .query("@customer.name AS who", order_by="@customer.name")
    )
    assert [r["who"] for r in q.fetch()] == ["Ada", "Bea"]
    for compound in (
        (a | b).query("$fk"),
        a | right.query("$mixed,$plain"),
        a | right.query("$keyed,$other"),
    ):
        with pytest.raises(ValueError, match="unambiguous projected relation"):
            compound.query("@fk.name").compiled


def test_composite_navigation_requires_matching_positional_physical_members(app):
    _, db = app
    left = db.table("app.left_pair").query("$ref AS owner,$a AS first,$b AS second")
    right = db.table("app.right_pair")
    compound = left + right.query("$ref AS remote,$x,$y")
    q = compound.query("$owner AS named,$second AS b,$first AS a").query(
        "@named.name AS label", order_by="@named.name"
    )
    assert [r["label"] for r in q.fetch()] == ["Eleven", "Twelve", "Twenty-one"]
    assert q.sqltext.count('JOIN "pg_temp"."owner"') == 1
    for ambiguous in (compound.query("$owner,$first"), left | right.query("$ref,$y,$x")):
        assert ambiguous.count() > 0
        with pytest.raises(ValueError, match="unambiguous projected relation"):
            ambiguous.query("@owner.name").compiled


def test_same_database_owner_different_sessions_rejected_before_execution(app):
    owner, db = app
    other = owner.session("different_call_session")
    try:
        a = db.table("app.invoice").query("$who")
        b = other.table("app.payment").query("$payer")
        with pytest.raises(ValueError, match="same session"):
            a + b
        assert not other._connections
    finally:
        other.closeConnection()


@pytest.mark.parametrize(
    ("projection", "public"), [("Cliente", "cliente"), ('"Cliente"', "Cliente")]
)
def test_postgres_case_folding_of_exposed_aliases(app, projection, public):
    _, db = app
    a = db.table("app.invoice").query(f"$who AS {projection}", where="$id=1")
    b = db.table("app.payment").query("$payer AS who", where="$id=11")
    q = (a | b).query(f"@{public}.name AS who", order_by=f"@{public}.name")
    assert [r["who"] for r in q.fetch()] == ["Ada", "Bea"]


def test_each_branch_keeps_its_own_policy_and_bind_values(app):
    _, db = app
    try:
        db.currentEnv.update(current_invoice_customer=1, current_payment_customer=2)
        invoices = db.table("app.invoice").query("$who AS link", where="$id<=:bound", bound=3)
        payments = db.table("app.payment").query("$payer AS link", where="$id<=:bound", bound=11)
        q = (invoices | payments).query("@link.name AS contact", order_by="@link.name")
        compiled = q.compiled
        assert [r["contact"] for r in q.fetch()] == ["Ada", "Bea"]
        db.currentEnv.update(current_invoice_customer=2, current_payment_customer=3)
        assert q.compiled is compiled
        assert [r["contact"] for r in q.fetch()] == ["Bea"]
    finally:
        db.currentEnv.update(current_invoice_customer=None, current_payment_customer=None)


def test_incompatible_cross_table_projections_rejected_at_compile_time(app):
    _, db = app
    invoices = db.table("app.invoice").query("$who")
    with pytest.raises(ValueError, match="Incompatible types"):
        (invoices + db.table("app.customer").query("$name")).compiled
    with pytest.raises(ValueError, match="same number"):
        (invoices + db.table("app.customer").query("$id,$name")).compiled


def test_model_alias_uses_its_own_declared_or_inherited_edge(app):
    _, db = app
    inv = db.table("app.invoice")
    pay = db.table("app.payment")
    inherited = inv.query("$customer_alias AS link", where="$id=1")
    regular = pay.query("$payer AS link", where="$id=11")
    q = (inherited | regular).query("@link.name AS who", order_by="@link.name")
    assert [r["who"] for r in q.fetch()] == ["Ada", "Bea"]
    declared = inv.query("$chosen_supplier AS link", where="$id=1")
    with pytest.raises(ValueError, match="unambiguous projected relation"):
        (declared | regular).query("@link.name").compiled
    suppliers = (declared | pay.query("$vendor", where="$id=11")).query(
        "@link.name AS who", order_by="@link.name"
    )
    assert [r["who"] for r in suppliers.fetch()] == ["Firm", "Vendor"]


def test_other_backends_keep_composition_disabled():
    from asqueel.contracts import UnsupportedFeatureError

    config = SqlDatabaseConfig()
    root = config.source.db("sqlite", implementation="sqlite")
    root.connection("main", database=":memory:")
    pkg = root.packages().package("app")
    for name in ("invoice", "payment"):
        pkg.table(name, pkey="id").column("id", dtype="I")
    owner = AsqueelDb(config)
    try:
        db = owner.session()
        with pytest.raises(UnsupportedFeatureError, match="query composition"):
            db.table("app.invoice").query("$id") | db.table("app.payment").query("$id")
    finally:
        owner.close()
