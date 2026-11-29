"""PostgreSQL physical SELECTs must keep correlation, cardinality and SQL types."""

import psycopg
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError
from tests.native_support import postgres_dsn

pytestmark = pytest.mark.postgresql


@pytest.fixture(scope="module")
def people():
    config = SqlDatabaseConfig()
    root = config.source.db("measure", implementation="postgres")
    root.connection("main", dsn=postgres_dsn())
    pkg = root.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    parent = pkg.table("parent", pkey="id")
    parent.column("id", dtype="I")
    parent.column("alt", dtype="I")
    fact = pkg.table("fact", pkey="id")
    for name in ("id", "cid", "amount"):
        fact.column(name, dtype="I")
    for key in ("id", "alt"):
        for name, expr in [
            ("n", "count(*)"),
            ("s", "sum($amount)"),
            ("z", "coalesce(sum($amount),0)"),
        ]:
            parent.formulaColumn(
                name + "_" + key,
                dtype="L",
                select=dict(table="app.fact", columns=expr, where=f"$cid=#THIS.{key}"),
            )
    parent.formulaColumn(
        "one", dtype="I", select=dict(table="app.fact", columns="$amount", where="$cid=#THIS.id")
    )
    owner = AsqueelDb(config)
    db = owner.session()
    try:
        for statement in [
            "CREATE TEMP TABLE parent(id integer,alt integer)",
            "CREATE TEMP TABLE fact(id integer,cid integer,amount integer)",
            "INSERT INTO parent VALUES (1,2),(2,3),(3,1),(4,NULL)",
            "INSERT INTO fact VALUES (1,1,9),(2,1,NULL),(3,2,NULL),(4,NULL,100)",
        ]:
            db.execute(statement).close()
        db.commit()
        yield db.table("app.parent")
    finally:
        db.rollback()
        owner.close()


@pytest.mark.parametrize("strategy", ["scalar", "lateral", "grouped", "auto"])
def test_different_correlations_keep_rows_nulls_and_types(people, monkeypatch, strategy):
    monkeypatch.setattr(people.db.compiler.context_class, "aggregate_strategy", strategy)
    q = people.query("$id,$n_id,$s_id,$z_id,$n_alt,$s_alt,$z_alt", order_by="$id")
    expected = [
        (1, 2, 9, 9, 1, None, 0),
        (2, 1, None, 0, 0, None, 0),
        (3, 0, None, 0, 2, 9, 9),
        (4, 0, None, 0, 0, None, 0),
    ]
    assert [tuple(row) for row in q.fetch()] == expected
    with people.db._connection_state["connection"].execute(
        q.sqltext, dict(q.compiled.params)
    ) as cur:
        assert [c.type_code for c in cur.description] == [23, 20, 20, 20, 20, 20, 20]
    if strategy != "scalar":
        assert q.sqltext.count("LEFT JOIN") == 2
    assert ("LATERAL" in q.sqltext) == (strategy == "lateral")


@pytest.mark.parametrize("strategy", ["auto", "lateral", "grouped"])
def test_exists_aggregate_is_true_for_a_parent_with_no_children(people, monkeypatch, strategy):
    monkeypatch.setattr(people.db.compiler.context_class, "aggregate_strategy", strategy)
    q = people.query("$id,$n_id,$s_id", where="EXISTS($n_id)", order_by="$id")
    assert [r["id"] for r in q.fetch()] == [1, 2, 3, 4]
    assert "LATERAL" not in q.sqltext
    assert people.query("$id", where="NOT EXISTS($n_id)").fetch() == []


def test_scalar_cardinality_error_survives_optimizer(people):
    q = people.query("$id,$one,$n_id,$s_id", where="$id=1")
    with pytest.raises(psycopg.errors.CardinalityViolation):
        q.fetch()
    people.db.rollback()


def test_composed_dynamic_env_and_frozen_explicit_override(people):
    db = people.db
    db.currentEnv.update(bound=1)
    leaf = people.query("$id", where="$id=:env_bound")
    explicit = people.query("$id", where="$id=:env_bound", env_bound=2)
    q = (leaf | explicit).query("$id", order_by="$id")
    original = q.compiled
    assert [r["id"] for r in q.fetch()] == [1, 2]
    db.currentEnv.update(bound=4)
    assert q.compiled is original
    assert [r["id"] for r in q.fetch()] == [2, 4]
    assert q.count() == 2
    assert [r["id"] for chunk in q.iterfetch(1) for r in chunk] == [2, 4]


def test_composed_read_diagnostics(people):
    rows = people.query("$id")
    with pytest.raises(ValueError, match="same table and session"):
        rows | people.db.table("app.fact").query("$id")
    with pytest.raises(ValueError, match="same number"):
        (rows + people.query("$id,$alt")).compiled
    with pytest.raises(ValueError, match="not exposed"):
        rows.query("$alt").compiled
    with pytest.raises(UnsupportedFeatureError, match="FOR UPDATE"):
        (rows + people.query("$id", for_update=True)).compiled
    with pytest.raises(UnsupportedFeatureError, match="read-only"):
        rows.query().sql_delete()


@pytest.mark.parametrize(
    ("condition", "pushdown"),
    [
        ("$id<=:bound", True),
        ("$n_id>=1 AND $id<=:bound", True),
        ("$id<=:bound AND $n_id>=1", True),
        ("$id<=:bound OR $n_id=0", False),
        ("NOT($id<=:bound)", False),
        ("$id<=:bound AND COALESCE($s_id,0)>=0", False),
    ],
)
def test_pushdown_keeps_outer_predicate_and_requires_a_provable_conjunction(
    people, monkeypatch, condition, pushdown
):
    def view():
        return people.query("$id,$n_id,$s_id", where=condition, bound=2, order_by="$id")

    expected = view()
    with monkeypatch.context() as patch:
        patch.setattr(people.db.compiler.context_class, "aggregate_strategy", "scalar")
        previous = [tuple(r) for r in view().fetch()]
    assert [tuple(r) for r in expected.fetch()] == previous
    assert ('WHERE "t0_t0"."cid"<=%(bound)s' in expected.sqltext) == pushdown
    assert '"t0"."id"<=%(bound)s' in expected.sqltext


def test_parent_page_and_unique_parent_use_indexable_correlation(people):
    for condition, order, limit in [("$id=:bound", "$id", None), ("$id<=:bound", "$alt", 2)]:
        q = people.query("$id,$n_id,$s_id", where=condition, bound=3, order_by=order, limit=limit)
        assert "LATERAL" in q.sqltext
    page = people.query("$id,$n_id,$s_id", where="$id<=:bound", bound=3, order_by="$id", limit=2)
    assert 'WHERE "t0_t0"."cid"<=%(bound)s' in page.sqltext
    assert [tuple(r) for r in page.fetch()] == [(1, 2, 9), (2, 1, None)]


def test_derived_wildcard_preserves_quoted_name_and_rejects_duplicate_names(people):
    q = people.query('$id AS "Customer number"', where="$id=2").query()
    assert q.fetch()[0]["Customer number"] == 2
    with pytest.raises(ValueError, match="unique"):
        people.query("$id AS repeated,$alt AS repeated").query().compiled
