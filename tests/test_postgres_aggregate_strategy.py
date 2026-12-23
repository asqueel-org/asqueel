"""PostgreSQL physical SELECTs must keep correlation, cardinality and SQL types."""

import psycopg
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel.contracts import UnsupportedFeatureError
from tests.native_support import assert_single_detail_aggregate, postgres_dsn

pytestmark = pytest.mark.postgresql


@pytest.fixture(scope="module")
def people():
    yield from _people()


@pytest.fixture(scope="module")
def python_people():
    # Strategy switches belong to the Python compiler. Keep its temporary
    # tables and compiler state separate from the default-engine tests.
    yield from _people(read_compiler="python")


def _people(**compiler_options):
    config = SqlDatabaseConfig()
    root = config.source.db("measure", implementation="postgres")
    root.connection("main", dsn=postgres_dsn())
    pkg = root.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    parent = pkg.table("parent", pkey="id")
    parent.column("id", dtype="I")
    parent.column("alt", dtype="I")
    parent.column("k", dtype="I")
    parent.column("chosen", dtype="I")
    fact = pkg.table("fact", pkey="id")
    fact.column("cid", dtype="I").relation("app.parent.id", relation_name="facts")
    fact.column("day", dtype="D")
    parent.virtualRelation(
        "recent", relation="@facts", condition="$day >= '2025-01-01' AND $day < '2026-01-01'"
    )
    parent.virtualRelation("other", relation="@facts", condition="$amount IS NULL")
    parent.formulaColumn("has_facts", dtype="B", exists=dict(table="app.fact", where="$cid=#THIS.id"))
    parent.formulaColumn(
        "threshold",
        dtype="N",
        select=dict(
            table="app.fact", columns="SUM($amount) / NULLIF(COUNT(*), 0)", where="$cid=#THIS.id"
        ),
    )
    parent.virtualRelation(
        "large", relation="@facts", condition="$amount > :var_limit", var_limit="$threshold"
    )
    parent.formulaColumn("mean", "@facts.avg($amount)", dtype="N")
    parent.virtualRelation("above_mean", relation="@facts", condition="$amount > :var_limit",
                           var_limit="$mean")
    parent.formulaColumn("recent_mean", "@recent.avg($amount)", dtype="N")
    parent.virtualRelation("above_recent", relation="@facts", condition="$amount > :var_limit",
                           var_limit="$recent_mean")
    parent.virtualRelation("large_recent", relation="@large", condition="$day >= '2025-01-01'")
    for name in ("id", "amount"):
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
    for fn in ("min", "max", "avg"):
        parent.formulaColumn(
            fn + "_amount",
            dtype="N",
            select=dict(table="app.fact", columns=f"{fn}($amount)", where="$cid=#THIS.id"),
        )
    sale = pkg.table("sale", pkey="id")
    sale.column("cid", dtype="I").relation("app.parent.id", relation_name="sales")
    for field in ("id", "product", "amount"):
        sale.column(field, dtype="I")
    sale.column("units", dtype="I")
    sale.column("price", dtype="N", size="14,2")
    for name, key, target in (("by_product", "$product", "fact"), ("by_sale", "$id", "sale")):
        parent.formulaColumn(
            name,
            dtype="I",
            select=dict(
                table="app.sale",
                columns=key,
                where="@cid.id=#THIS.id",
                group_by=key,
                order_by=f"SUM($amount) DESC, {key}",
                limit=1,
            ),
        ).relation(f"app.{target}.id", relation_name=name + "_parents")
    for name, order in (("winner", "$product"), ("reverse_pick", "$product DESC")):
        parent.formulaColumn(
            name,
            dtype="I",
            select=dict(
                table="app.sale",
                columns="$product",
                where="$cid=#THIS.id",
                group_by="$product",
                order_by=f"SUM($amount) DESC, {order}",
                limit=1,
            ),
        ).relation("app.fact.id", relation_name=name + "_parents")
    parent.formulaColumn(
        "best_sale",
        dtype="I",
        select=dict(
            table="app.sale",
            columns="$id",
            where="$cid=#THIS.id",
            group_by="$id",
            order_by="SUM($amount) DESC, $id",
            limit=1,
        ),
    ).relation("app.sale.id", relation_name="best_sale_parents")
    parent.formulaColumn(
        "sold",
        dtype="L",
        select=dict(
            table="app.sale",
            columns="SUM($amount)",
            where="$cid=#THIS.id AND $product=#THIS.winner",
        ),
    )
    for name, expr in (
        ("units", "SUM($units)"), ("avg_units", "AVG($units)"),
        ("min_units", "MIN($units)"), ("max_units", "MAX($units)"),
        ("n_units", "COUNT($units)"), ("n_rows", "COUNT(*)"),
        ("price_sum", "SUM($price)"), ("adjusted", "SUM($units + 1)"),
    ):
        parent.formulaColumn(
            name, dtype="N",
            select=dict(table="app.sale", columns=expr,
                        where="@cid.id=#THIS.id AND $product=#THIS.by_product"),
        )
    for param in ("a", "b"):
        parent.formulaColumn(
            "filtered_" + param, dtype="L",
            select=dict(table="app.sale", columns="SUM($units)",
                        where=f"$cid=#THIS.id AND $amount>=:{param} AND $product=#THIS.pick_left"),
        )
    for label, param, value in [
        ("low", "floor", 2),
        ("same", "other", 2),
        ("high", "floor", 5),
        ("left", "a", None),
        ("right", "b", None),
    ]:
        options = dict(where=f"$cid=#THIS.id AND $amount>=:{param}")
        if value is not None:
            options["sqlparams"] = {param: value}
        parent.formulaColumn(
            "num_" + label,
            dtype="L",
            select=dict(table="app.sale", columns="COUNT(*)", **options),
        )
        parent.formulaColumn(
            "pick_" + label,
            dtype="I",
            select=dict(
                table="app.sale",
                columns="$product",
                group_by="$product",
                order_by="SUM($amount) DESC, $product",
                limit=1,
                **options,
            ),
        ).relation("app.fact.id", relation_name="picked_" + label)
    for label, floor in [("same", 2), ("different", 5)]:
        parent.formulaColumn(
            "sold_" + label,
            dtype="L",
            select=dict(
                table="app.sale",
                columns="SUM($amount)",
                sqlparams={"minval": floor},
                where="$cid=#THIS.id AND $amount>=:minval AND $product=#THIS.pick_low",
            ),
        )
    for level in range(1, 9):
        prev = f"$branch{level - 1}"
        parent.formulaColumn(
            f"branch{level}", dtype="L",
            select=dict(table="app.parent", columns="$id + $n_id" if level == 1 else f"{prev} + {prev}",
                        where="$id=#THIS.alt"),
        )
    for name, expr, key in [
        ("direct", "$id", "id"), ("other_id", "$id", "alt"),
        ("volatile_value", "random()", "id"), ("rank_total", "$winner + $sold", "id"),
    ]:
        parent.formulaColumn(name, dtype="L", select=dict(
            table="app.parent", columns=expr, where=f"$id=#THIS.{key}"
        ))
    for name, param, value in [("u", "u", None), ("v", "v", None), ("local1", "a", 1),
                               ("local2", "b", 1), ("local3", "c", 2)]:
        parent.formulaColumn(name, dtype="L", select=dict(
            table="app.parent", columns="$id", where=f"$id=#THIS.id AND $id>:{param}",
            sqlparams={} if value is None else {param: value},
        ))
    owner = AsqueelDb(config, **compiler_options)
    db = owner.open()
    try:
        for statement in [
            "CREATE TEMP TABLE sale(id integer,cid integer,product integer,amount integer)",
            "INSERT INTO sale VALUES (1,1,1,2),(2,1,1,3),(3,1,2,5),(4,2,2,8)",
            "ALTER TABLE sale ADD COLUMN units integer, ADD COLUMN price numeric(14,2)",
            "UPDATE sale SET units=CASE id WHEN 1 THEN 3 WHEN 2 THEN 7 WHEN 3 THEN 42 END, price=id",
            "CREATE TEMP TABLE parent(id integer,alt integer,k integer,chosen integer)",
            "CREATE TEMP TABLE fact(id integer,cid integer,amount integer,day date)",
            "INSERT INTO parent(id,alt) VALUES (1,2),(2,3),(3,1),(4,NULL)",
            "INSERT INTO fact VALUES (1,1,9,'2025-01-01'),(2,1,NULL,'2024-12-31'),"
            "(3,2,NULL,'2025-12-31'),(4,NULL,100,'2026-01-01')",
        ]:
            db.execute(statement).close()
        db.commit()
        yield db.table("app.parent")
    finally:
        db.rollback()
        owner.close()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("extended", [False, True])
def test_different_correlations_keep_rows_nulls_and_types(python_people, monkeypatch, shared, extended):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", extended)
    monkeypatch.setattr(python_people.db.compiler.context_class, "share_aggregates", shared)
    q = python_people.query("$id,$n_id,$s_id,$z_id,$n_alt,$s_alt,$z_alt", order_by="$id")
    expected = [
        (1, 2, 9, 9, 1, None, 0),
        (2, 1, None, 0, 0, None, 0),
        (3, 0, None, 0, 2, 9, 9),
        (4, 0, None, 0, 0, None, 0),
    ]
    assert [tuple(row) for row in q.fetch()] == expected
    with python_people.db._connection_state["connection"].execute(
        q.sqltext, dict(q.compiled.params)
    ) as cur:
        assert [c.type_code for c in cur.description] == [23, 20, 20, 20, 20, 20, 20]
    assert q.sqltext.count("LEFT JOIN LATERAL") == (2 if shared and not extended else 0)
    assert q.sqltext.count("GROUP BY") == (2 if shared and extended else 0)


def test_exists_aggregate_is_true_for_a_parent_with_no_children(people):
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
    assert (rows | people.db.table("app.fact").query("$id")).count() == 8
    with pytest.raises(ValueError, match="same number"):
        (rows + people.query("$id,$alt")).compiled
    with pytest.raises(ValueError, match="not exposed"):
        rows.query("$alt").compiled
    with pytest.raises(UnsupportedFeatureError, match="FOR UPDATE"):
        (rows + people.query("$id", for_update=True)).compiled
    with pytest.raises(UnsupportedFeatureError, match="read-only"):
        rows.query().sql_delete()


@pytest.mark.parametrize(
    "condition",
    [
        "$id<=:bound",
        "$n_id>=1 AND $id<=:bound",
        "$id<=:bound AND $n_id>=1",
        "$id<=:bound OR $n_id=0",
        "NOT($id<=:bound)",
        "$id<=:bound AND COALESCE($s_id,0)>=0",
    ],
)
def test_shared_aggregates_keep_the_outer_predicate(python_people, monkeypatch, condition):
    def view():
        return python_people.query("$id,$n_id,$s_id", where=condition, bound=2, order_by="$id")

    expected = view()
    with monkeypatch.context() as patch:
        patch.setattr(python_people.db.compiler.context_class, "share_aggregates", False)
        previous = [tuple(r) for r in view().fetch()]
    assert [tuple(r) for r in expected.fetch()] == previous
    assert "LEFT JOIN LATERAL" in expected.sqltext
    assert '"t0"."id"<=%(bound)s' in expected.sqltext


def test_parent_page_and_unique_parent_use_lateral(people):
    for condition, order, limit in [
        ("$id=:bound", "$id", None),
        ("$id<=:bound", "$alt", 2),
        ("$id<=:bound", "$id", 2),
    ]:
        q = people.query("$id,$n_id,$s_id", where=condition, bound=3, order_by=order, limit=limit)
        assert "LEFT JOIN LATERAL" in q.sqltext
    page = people.query("$id,$n_id,$s_id", where="$id<=:bound", bound=3, order_by="$id", limit=2)
    assert [tuple(r) for r in page.fetch()] == [(1, 2, 9), (2, 1, None)]


def test_derived_wildcard_preserves_quoted_name_and_rejects_duplicate_names(people):
    q = people.query('$id AS "Customer number"', where="$id=2").query()
    assert q.fetch()[0]["Customer number"] == 2
    with pytest.raises(ValueError, match="unique"):
        people.query("$id AS repeated,$alt AS repeated").query().compiled


def test_extended_measures(people):
    q = people.query("$id,$n_id,$s_id,$min_amount,$max_amount,$avg_amount", order_by="$id")
    assert q.sqltext.count("GROUP BY") == 1
    assert_single_detail_aggregate(people.db, q, "fact")
    assert [tuple(row) for row in q.fetch()] == [
        (1, 2, 9, 9, 9, 9),
        (2, 1, None, None, None, None),
        (3, 0, None, None, None, None),
        (4, 0, None, None, None, None),
    ]


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    "dependent,values",
    [
        ("@winner.amount", [9, None, None, None]),
        ("$sold", [5, 8, None, None]),
    ],
)
def test_grouped_top_in_join_or_child(python_people, monkeypatch, shared, dependent, values):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", shared)
    q = python_people.query(f"$id,$winner,{dependent}", order_by="$id")
    assert q.sqltext.count("LIMIT 1") == (1 if shared else 2)
    assert q.sqltext.count("LEFT JOIN LATERAL") == int(shared)
    if shared:
        assert q.sqltext.count("SELECT") == 2
    assert [tuple(row) for row in q.fetch()] == list(zip(range(1, 5), [1, 2, None, None], values))


def test_grouped_top_fallbacks(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query("$id,$winner,$reverse_pick", order_by="$id")
    assert "LATERAL" not in q.sqltext
    assert tuple(q.fetch()[0]) == (1, 1, 2)
    q = python_people.query("$id,$winner", where="EXISTS($winner)", order_by="$id")
    assert "LATERAL" not in q.sqltext
    assert [tuple(row) for row in q.fetch()] == [(1, 1), (2, 2)]


def test_two_grouped_tops_keep_separate_choices(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query(
        "$id,$winner,@winner.amount AS product_value,$best_sale,@best_sale.amount AS sale_value",
        order_by="$id",
    )
    assert q.sqltext.count("LEFT JOIN LATERAL") == q.sqltext.count("LIMIT 1") == 2
    assert [tuple(row) for row in q.fetch()] == [
        (1, 1, 9, 3, 5),
        (2, 2, None, 4, 8),
        (3, None, None, None, None),
        (4, None, None, None, None),
    ]


@pytest.mark.parametrize("options", [{}, {"where": "$id<=:bound", "bound": 3}, {"limit": 2}])
@pytest.mark.parametrize("relation", ["recent", "large_recent"])
def test_filtered_measures(python_people, monkeypatch, options, relation):
    first = "large" if relation == "large_recent" else "facts"
    columns = (
        f"$id,@{first}.aggregate(count() AS n,sum($amount) AS s),"
        f"@{relation}.aggregate(count() AS nr,sum($amount) AS sr)"
    )
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", False)
    baseline = python_people.query(columns, order_by="$id", **options)
    expected = [tuple(r) for r in baseline.fetch()]
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = python_people.query(columns, order_by="$id", **options)
    assert ("LEFT JOIN LATERAL" in q.sqltext) == bool(options)
    assert q.sqltext.count("FILTER (WHERE") == 2
    assert q.sqltext.count("NULLIF") == int(first == "large")
    assert [tuple(r) for r in q.fetch()] == expected
    assert expected[0][-2:] == (1, 9)
    assert expected[1][-2:] == (int(first == "facts"), None)


def test_extended_fallbacks(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    for query in (
        python_people.query("$id,$n_id,$s_id", where="EXISTS($n_id)"),
        python_people.query("$id,@other.aggregate(count() AS n,sum($amount) AS s)"),
        python_people.query("$id,@large.aggregate(count() AS n)", where="$id=1"),
    ):
        assert "GROUP BY" not in query.sqltext
        assert "\x00" not in query.sqltext
        assert query.fetch()


def test_grouped_count_zero_and_combined_parent_filter(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    for extra in ("", " AND $id<=4"):
        q = python_people.query(
            "$id,$n_id,$s_id,$z_id",
            where="$n_id>=:minimum" + extra,
            minimum=0,
            order_by="$s_id DESC,$id",
            limit=4,
        )
        assert ("LATERAL" in q.sqltext) == bool(extra)
        assert sorted(tuple(r) for r in q.fetch()) == [
            (1, 2, 9, 9),
            (2, 1, None, 0),
            (3, 0, None, 0),
            (4, 0, None, 0),
        ]


def test_fused_null_key_and_scalar_fallback(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    python_people.db.execute("INSERT INTO sale VALUES (5,3,NULL,99)").close()
    try:
        for cols in ("$winner,$sold", "$sold"):
            q = python_people.query(cols, where="$id=3")
            assert tuple(q.fetch()[0]) == (None,) * len(cols.split(","))
            assert ("LATERAL" in q.sqltext) == ("winner" in cols)
    finally:
        python_people.db.rollback()


@pytest.mark.parametrize("options", [{}, {"limit": 1}, {"where": "$id=:key", "key": 2}])
def test_joined_rankings_choose_plan_per_scope(python_people, monkeypatch, options):
    columns = "$id,$by_product,@by_product.amount AS price,$by_sale,@by_sale.amount AS value"
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", False)
    previous = python_people.query(columns, order_by="$id", **options)
    expected = [tuple(r) for r in previous.fetch()]
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    current = python_people.query(columns, order_by="$id", **options)
    assert current.sqltext.count("DISTINCT ON") == (0 if options else 2)
    assert current.sqltext.count("LEFT JOIN LATERAL") == (2 if options else 0)
    assert [tuple(r) for r in current.fetch()] == expected
    assert "DISTINCT ON" not in previous.sqltext


def test_isolated_compiler_options_and_composed_query(python_people, monkeypatch):
    compiler = python_people.db.compiler
    assert compiler.extended_measures is compiler.share_grouped_top is True
    default = type(compiler).extended_measures
    monkeypatch.setattr(compiler, "extended_measures", not default)
    assert type(compiler).extended_measures is default
    assert compiler.extended_measures is not default
    monkeypatch.setattr(compiler, "extended_measures", True)
    view = python_people.query("$id,$n_id,$s_id").query(
        "$id,$n_id", where="$n_id>=:minimum", minimum=1, order_by="$id"
    )
    assert [tuple(r) for r in view.fetch()] == [(1, 2), (2, 1)]


@pytest.mark.parametrize("options", [{}, {"where": "$id=:floor", "floor": 1}])
def test_local_bindings_share_only_equal_filters(people, options):
    q = people.query(
        "$id,$num_low,$num_same,$num_high,$pick_low,$pick_same,$pick_high,@pick_low.amount",
        order_by="$id",
        **options,
    )
    assert tuple(q.fetch()[0]) == (1, 3, 3, 1, 1, 1, 2, 9)
    assert q.sqltext.count("COUNT(*)") == 2
    assert q.sqltext.count("LIMIT 1") == 2
    assert q.sqltext.count("LEFT JOIN LATERAL") == (2 if options else 1)
    if options:
        assert tuple(q.fetch(floor=2)[0]) == (2, 1, 1, 1, 2, 2, 2, None)


def test_separate_public_inputs_even_with_equal_defaults(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query("$num_left,$num_right,$pick_left,$pick_right", where="$id=1", a=2, b=2)
    plan = q.compiled
    assert tuple(q.fetch()[0]) == (3, 3, 1, 1)
    assert tuple(q.fetch(b=5)[0]) == (3, 1, 1, 2)
    assert tuple(q.fetch(a=None)[0]) == (0, 3, None, 1)
    assert q.compiled is plan


def test_parameterized_top_in_on_and_dependent_formula(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query("$pick_low,@pick_low.amount,$sold_same,$sold_different", where="$id=1")
    assert tuple(q.fetch()[0]) == (1, 9, 5, None)
    assert q.sqltext.count("SELECT") == 3
    assert q.sqltext.count("LIMIT 1") == 1


def test_repeated_public_parameter_supplied_only_at_fetch(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query(
        "$id,$num_left,$pick_left,@pick_left.amount",
        where="$id=1 AND $num_left>=1",
    )
    plan = q.compiled
    assert q.sqltext.count("LEFT JOIN LATERAL") == 2
    assert tuple(q.fetch(a=2)[0]) == (1, 3, 1, 9)
    assert tuple(q.fetch(a=5)[0]) == (1, 1, 2, None)
    assert not q.fetch(a=None)
    assert q.compiled is plan


def test_generated_sources_do_not_expose_bare_k_or_chosen(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query("$id,$n_id,$s_id,$winner,@winner.amount", order_by="k,chosen,$id")
    assert "GROUP BY" in q.sqltext and "LEFT JOIN LATERAL" in q.sqltext
    assert [r["id"] for r in q.fetch()] == [1, 2, 3, 4]


def test_page_before_projection_keeps_hidden_keys_and_bindings(python_people, monkeypatch):
    compiler = python_people.db.compiler
    monkeypatch.setattr(compiler, "extended_measures", True)
    monkeypatch.setattr(compiler, "share_grouped_top", True)
    q = python_people.query(
        "$n_id,$s_id,$winner,@winner.amount,$sold",
        where="$id>=:start",
        order_by="$alt DESC NULLS LAST,$id",
        limit=2,
        offset=1,
    )
    sql = q.sqltext
    assert " FROM (SELECT " in sql and sql.index("OFFSET 1") < sql.index("LEFT JOIN")
    assert sql.count('ORDER BY "t0"."alt" DESC NULLS LAST') == 2
    assert sql.count("LIMIT 2") == 1
    assert sql.count("LEFT JOIN LATERAL") == 2
    assert [tuple(r) for r in q.fetch(start=1)] == [(2, 9, 1, 9, 5), (0, None, None, None, None)]
    assert [tuple(r) for r in q.fetch(start=2)] == [(0, None, None, None, None)] * 2


@pytest.mark.parametrize(
    "op,ids",
    [
        ("union", [1, 2, 3]),
        ("unionAll", [1, 2, 2, 3]),
        ("intersect", [2]),
        ("except_", [1]),
    ],
)
def test_parent_page_inside_chained_set_operands(python_people, monkeypatch, op, ids):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)

    def branch(start):
        return python_people.query(
            "$id,$n_id,$s_id", where="$id>=:start", start=start, order_by="$id", limit=2
        ).query("$id,$n_id")

    combined = getattr(branch(1), op)(branch(2))
    q = combined.query("$id,$n_id").query("$id", order_by="$id")
    assert q.sqltext.count("LIMIT 2") == 2
    assert q.sqltext.count("LEFT JOIN LATERAL") == 2
    assert [r["id"] for r in q.fetch()] == ids
    assert q.count() == len(ids)


@pytest.mark.parametrize(
    "options",
    [
        dict(order_by="ABS($alt),$id"),
        dict(order_by="$id", distinct=True),
        dict(order_by="$id", where="$winner IS NOT NULL"),
        dict(order_by="$winner,$id"),
    ],
)
def test_page_never_crosses_unknown_or_dependent_clauses(python_people, monkeypatch, options):
    compiler = python_people.db.compiler
    monkeypatch.setattr(compiler, "share_grouped_top", False)
    baseline = python_people.query("$id,$winner,$sold", limit=2, **options)
    expected = [tuple(row) for row in baseline.fetch()]
    monkeypatch.setattr(compiler, "share_grouped_top", True)
    q = python_people.query("$id,$winner,$sold", limit=2, **options)
    assert " FROM (SELECT " not in q.sqltext
    if "$winner" not in options["order_by"]:
        assert "LEFT JOIN LATERAL" not in q.sqltext
    assert [tuple(row) for row in q.fetch()] == expected


def test_page_propagates_through_transparent_scopes_only(python_people, monkeypatch):
    compiler = python_people.db.compiler
    monkeypatch.setattr(compiler, "extended_measures", True)
    monkeypatch.setattr(compiler, "share_grouped_top", True)
    leaf = python_people.query("$id,$alt,$n_id,$s_id,$winner,$sold")
    chain = leaf.query().query("$id,$alt,$n_id,$winner,$sold")
    page = chain.query("$id,$sold", order_by="$alt DESC NULLS LAST,$id", limit=2, offset=1)
    assert page.sqltext.count("LIMIT 3") == 1
    assert page.sqltext.count("OFFSET 1") == 1
    assert page.sqltext.index("LIMIT 3") < page.sqltext.index("LEFT JOIN LATERAL")
    assert [tuple(row) for row in page.fetch()] == [(1, 5), (3, None)]
    filtered = chain.query("$id", where="$id>=3", order_by="$id", limit=1)
    assert filtered.sqltext.count(" FROM (SELECT ") == 3  # Only the three explicit query scopes.
    assert [r["id"] for r in filtered.fetch()] == [3]
    assert "LEFT JOIN LATERAL" not in filtered.sqltext
    assert "LIMIT 3" not in leaf.sqltext


def test_outer_page_does_not_truncate_set_branches(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    first = python_people.query("$id,$n_id,$s_id", where="$id<=3")
    second = python_people.query("$id,$n_id,$s_id", where="$id>=3")
    page = (first & second).query("$id", order_by="$id", limit=1)
    assert page.sqltext.count("LIMIT 1") == 1
    assert [row["id"] for row in page.fetch()] == [3]


@pytest.mark.parametrize("use_set", [False, True])
def test_outer_filter_avoids_global_aggregation(python_people, monkeypatch, use_set):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    source = python_people.query("$id,$n_id,$s_id")
    assert "GROUP BY" in source.sqltext
    inner = (source | source) if use_set else source.query()

    view = inner.query("$id,$n_id,$s_id", where="$id<=:bound", order_by="$id")
    assert "GROUP BY" not in view.sqltext
    assert view.sqltext.count("LEFT JOIN LATERAL") == (2 if use_set else 1)
    assert [tuple(row) for row in view.fetch(bound=1)] == [(1, 2, 9)] * (2 if use_set else 1)
    assert not view.fetch(bound=0)


def test_public_override_preserves_formula_locals_and_environment(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    branch = python_people.query(
        "$id,$num_low,$num_same,$pick_low,$pick_same", where="$id<=:floor", floor=1
    )
    q = (branch | branch).query(where="$id<=:floor AND $id=:env_selected", floor=1)
    assert q.compiled.parameter_targets == {"floor": ("read1_floor", "read2_floor", "read3_floor")}
    with python_people.db.tempEnv(selected=1):
        assert [tuple(r) for r in q.fetch()] == [(1, 3, 3, 1, 1)] * 2
        assert [tuple(r) for r in q.fetch(floor=5)] == [(1, 3, 3, 1, 1)] * 2
        assert q.count(floor=0) == 0
        with pytest.raises(ValueError, match="scalar parameter"):
            q.fetch(env_selected=2)
    with python_people.db.tempEnv(selected=3):
        assert [tuple(r) for chunk in q.iterfetch(1, floor=3) for r in chunk] == [
            (3, 0, 0, None, None)
        ] * 2


@pytest.mark.parametrize("composed", [False, True])
def test_local_floor_and_late_public_s1_floor(people, composed):
    q = people.query("$id,$num_low", where="$id=:s1_floor")
    if composed:
        q = q.query()
    with pytest.raises(ValueError, match="Missing query parameters: s1_floor"):
        q.fetch()
    assert [tuple(row) for row in q.fetch(s1_floor=1)] == [(1, 3)]
    assert q.fetch(s1_floor=None) == []
    with pytest.raises(ValueError, match="Missing query parameters: s1_floor"):
        q.fetch()


def test_nested_scalar_registry(python_people, monkeypatch):
    compiler = python_people.db.compiler
    monkeypatch.setattr(compiler, "extended_measures", False)
    monkeypatch.setattr(compiler, "share_grouped_top", False)
    baseline = python_people.query("$id,$branch8", order_by="$id")
    expected = [tuple(r) for r in baseline.fetch()]
    assert baseline.sqltext.upper().count("COUNT(*)") == 128
    monkeypatch.setattr(compiler, "extended_measures", True)
    q = python_people.query("$id,$branch8", order_by="$id")
    assert q.sqltext.upper().count("COUNT(*)") == 1
    assert q.sqltext.count("OFFSET 0") == 7
    assert [tuple(r) for r in q.fetch()] == expected
    assert expected[-1] == (4, None)
    assert q.count() == 4


def test_scalar_registry_retains_top_and_separate_correlations(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query("$rank_total + $rank_total AS twice,$direct,$other_id", order_by="$id")
    assert q.sqltext.count("LIMIT 1") == q.sqltext.count("OFFSET 0") == 1
    assert [tuple(r) for r in q.fetch()] == [(12, 1, 2), (20, 2, 3), (None, 3, 1), (None, 4, None)]


def test_scalar_registry_preserves_parameter_identity(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = python_people.query("$id,$local1,$local2,$local3,$u,$v", u=1, v=1, order_by="$id")
    assert q.sqltext.count("OFFSET 0") == 1
    assert tuple(q.fetch()[1]) == (2, 2, 2, None, 2, 2)
    assert tuple(q.fetch(v=3)[1]) == (2, 2, 2, None, 2, None)
    assert tuple(q.fetch(u=3)[1]) == (2, 2, 2, None, None, 2)


def test_scalar_registry_preserves_scalar_cardinality(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = python_people.query("$one + $one AS twice", where="$id=:pick", pick=3)
    assert "OFFSET 0" in q.sqltext
    assert tuple(q.fetch()[0]) == (None,)
    with pytest.raises(psycopg.errors.CardinalityViolation):
        q.fetch(pick=1)
    python_people.db.rollback()


def test_scalar_registry_fallbacks(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    repeated = "$direct + $direct AS twice"
    for q in (
        python_people.query("$volatile_value + $volatile_value AS twice"),
        python_people.query("CASE WHEN $id=1 THEN $one + $one ELSE 0 END AS result", where="$id>1"),
        python_people.query(repeated, where="EXISTS($direct)"),
        python_people.query(repeated, order_by="$id", limit=1),
        python_people.query(repeated).query(order_by="$twice", limit=1),
        python_people.query(repeated).query(where="$twice=2"),
    ):
        assert "OFFSET 0" not in q.sqltext and "\x00" not in q.sqltext
        assert q.fetch()


def test_scalar_registry_is_local_to_each_set_operand(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    def branch():
        return python_people.query("$id,$u + $u AS twice", where="$id<=:end", end=2)
    q = (branch() | branch()).query(order_by="$id")
    assert q.sqltext.count("OFFSET 0") == 2
    with pytest.raises(ValueError, match="Missing query parameters: u"):
        q.fetch()
    assert [tuple(r) for r in q.fetch(u=1)] == [(1, None)] * 2 + [(2, 4)] * 2
    assert [tuple(r) for r in q.fetch(u=0, end=1)] == [(1, 2)] * 2


@pytest.mark.parametrize("predicate, condition, expected", [
    ("@facts.exists()", "@facts.exists()", [(1, True), (2, True)]),
    ("@facts.exists()", "NOT @facts.exists()", [(3, False), (4, False)]),
    ("@facts.exists()", "$id>1 AND @facts.exists()", [(2, True)]),
    ("@facts.exists()", "NOT $has_facts", [(3, False), (4, False)]),
    ("@recent.exists()", "@recent.exists()", [(1, True), (2, True)]),
    ("@other.exists()", "NOT @other.exists()", [(3, False), (4, False)]),
])
def test_exists_filter_fixes_projection(python_people, monkeypatch, predicate, condition, expected):
    def make():
        return python_people.query(f"$id,{predicate} AS present", where=condition, order_by=f"{predicate},$id")

    monkeypatch.setattr(python_people.db.compiler, "extended_measures", False)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", False)
    baseline = make()
    assert baseline.sqltext.count("EXISTS") == 3
    assert [tuple(r) for r in baseline.fetch()] == expected
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = make()
    assert q.sqltext.count("EXISTS") == 1
    assert "LATERAL" not in q.sqltext
    assert [tuple(r) for r in q.fetch()] == expected
    assert q.count() == len(expected)


def test_exists_filter_binds_independent_thresholds(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    expr = "@sales.exists($amount > :minimum)"
    q = python_people.query(f"$id,{expr} AS matching,@sales.exists($amount > :other) AS larger",
                     where=expr, order_by="$id", minimum=3, other=3)
    assert q.sqltext.count("EXISTS") == 2
    assert [tuple(r) for r in q.fetch(other=6)] == [(1, True, False), (2, True, True)]
    assert [tuple(r) for r in q.fetch(minimum=6, other=20)] == [(2, True, False)]
    assert q.fetch(minimum=None) == []


def test_exists_repeated_projection(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = python_people.query("$id,@facts.exists() AS present,NOT @facts.exists() AS absent", order_by="$id")
    assert q.sqltext.count("EXISTS") == q.sqltext.count("LEFT JOIN LATERAL") == 1
    assert [tuple(r) for r in q.fetch()] == [
        (1, True, False), (2, True, False), (3, False, True), (4, False, True)
    ]


def test_exists_conditional_and_volatile_fallbacks(python_people, monkeypatch):
    monkeypatch.setattr(python_people.db.compiler, "extended_measures", True)
    q = python_people.query("$id,@facts.exists() AS present", where="@facts.exists() OR $id=4", order_by="$id")
    assert [tuple(r) for r in q.fetch()] == [(1, True), (2, True), (4, False)]
    q = python_people.query("$id,@facts.exists() AS present", where="NOT (@facts.exists() AND $id=1)",
                     order_by="$id")
    assert [tuple(r) for r in q.fetch()] == [(2, True), (3, False), (4, False)]
    expr = "@facts.exists(random() > 0.5)"
    assert python_people.query(f"$id,{expr} AS present", where=expr).sqltext.count("EXISTS") == 2
    limited = python_people.query("$id,@facts.exists() AS a,@facts.exists() AS b", order_by="$id", limit=1)
    assert "LATERAL" not in limited.sqltext
    assert tuple(limited.fetch()[0]) == (1, True, True)


def test_inline_aggregate_filter_and_order_reuse_projection(people):
    q = people.query(
        "$id,@facts.aggregate(count() AS n)",
        where="@facts.count() >= :minimum",
        order_by="@facts.count() DESC,$id",
    )
    plan = q.compiled
    assert q.sqltext.count("COUNT(*)") == 1
    assert [tuple(r) for r in q.fetch(minimum=1)] == [(1, 2), (2, 1)]
    assert [tuple(r) for r in q.fetch(minimum=2)] == [(1, 2)]
    assert q.count(minimum=1) == 2
    assert q.compiled is plan


def test_scalar_and_multi_projection_share_measures(people):
    q = people.query(
        "$id,@recent.aggregate(count() AS n,sum($amount) AS total,avg($amount) AS mean),"
        "@recent.sum($amount * $id) AS weighted,@recent.count(DISTINCT $amount) AS kinds",
        where="@recent.count() >= :n AND @recent.count(DISTINCT $amount) >= 0",
        order_by="@recent.sum($amount) DESC NULLS LAST,@recent.avg($amount),"
        "@recent.sum($amount * $id),$id",
        n=0,
    )
    assert [tuple(r) for r in q.fetch()] == [
        (1, 1, 9, 9, 9, 1), (2, 1, None, None, None, 0),
        (3, 0, None, None, None, 0), (4, 0, None, None, None, 0),
    ]
    assert q.sqltext.count("COUNT(") == 2
    assert q.sqltext.count("SUM(") == 2
    assert q.sqltext.count("AVG(") == 1
    assert q.sqltext.count("LEFT JOIN LATERAL") == 1


@pytest.mark.parametrize("expr", ["@facts.exists()", "@recent.exists()", "NOT @facts.exists()"])
def test_exists_sort_reuses_exact_projection(people, expr):
    q = people.query(
        f"$id, COALESCE($alt,0) AS a, {expr} AS present",
        order_by=f"{expr} DESC NULLS LAST, $id", limit=3,
    )
    assert q.sqltext.count("EXISTS") == 1
    assert "ORDER BY 3 DESC NULLS LAST," in " ".join(q.sqltext.split())
    assert "LATERAL" not in q.sqltext
    expected = [3, 4, 1] if expr.startswith("NOT") else [1, 2, 3]
    assert [r["id"] for r in q.fetch()] == expected
    assert [r["id"] for r in q.query("$id", order_by="$id").fetch()] == sorted(expected)


def test_exists_sort_respects_identity_and_rebinding(people):
    expr = "@facts.exists($amount > :cut)"
    q = people.query(f"$id,{expr} AS present", order_by=f"{expr} DESC,$id DESC")
    plan = q.compiled
    assert q.sqltext.count("EXISTS") == 1
    assert [r["id"] for r in q.fetch(cut=5)] == [1, 4, 3, 2]
    assert [r["id"] for r in q.fetch(cut=10)] == [4, 3, 2, 1]
    assert q.compiled is plan
    other = people.query(f"$id,{expr} AS present", cut=5, other=5,
                         order_by="@facts.exists($amount > :other) DESC,$id DESC")
    assert other.sqltext.count("EXISTS") == 2
    assert tuple(other.fetch(other=10)[0]) == (4, False)


def test_exists_sort_does_not_replace_partial_or_volatile_expressions(people):
    expr = "@facts.exists()"
    q = people.query(f"$id,{expr} AS present", order_by=f"NOT {expr} DESC,$id")
    assert [r["id"] for r in q.fetch()] == [3, 4, 1, 2]
    q = people.query(f"$id,NOT {expr} AS absent", order_by=f"{expr} DESC,$id")
    assert [r["id"] for r in q.fetch()] == [1, 2, 3, 4]
    volatile = "@facts.exists(random()>0.5)"
    q = people.query(f"$id,{volatile} AS present", order_by=volatile)
    assert q.sqltext.count("EXISTS") == 2


@pytest.mark.parametrize("options", [{}, {"where": "$id<=:bound", "bound": 2}, {"limit": 1}])
def test_shared_mean_threshold_keeps_null_semantics(people, options):
    q = people.query(
        "$id,@above_mean.count() AS n,@above_mean.sum($amount) AS total",
        order_by="$id", **options,
    )
    assert q.sqltext.count("AVG(") == 1
    assert ("LEFT JOIN LATERAL" in q.sqltext) == bool(options)
    # Customer 1 has 9 and NULL. AVG is 9, while SUM / COUNT(*) is 4.5.
    rows = [tuple(row) for row in q.fetch()]
    assert rows == [(i, 0, None) for i in range(1, 1 + options.get("limit", options.get("bound", 4)))]
    filtered = people.query("$id,@above_recent.count() AS n,@above_recent.sum($amount) AS total",
                            order_by="$id")
    assert filtered.sqltext.count("AVG(") == 2
    assert tuple(filtered.fetch()[0]) == (1, 0, None)


def test_winner_aggregates_share_joined_source_and_keep_types(python_people, monkeypatch):
    # Products 1 and 2 tie on revenue. Product 1 wins by key, not by units.
    columns = ("$id,$by_product,$units,$avg_units,$min_units,$max_units,"
               "$n_units,$n_rows,$price_sum,@by_product.amount AS fact_value")
    python_people.db.execute("INSERT INTO sale VALUES (5,3,NULL,99,88,9), (6,3,1,1,7,1)").close()
    try:
        results = []
        for enabled in (False, True):
            monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", enabled)
            q = python_people.query(columns, order_by="$id")
            with python_people.db._connection_state["connection"].execute(
                q.sqltext, dict(q.compiled.params)
            ) as cur:
                results.append((cur.fetchall(), [(d.name, d.type_code) for d in cur.description]))
        assert results[0] == results[1]
        assert results[1][0] == [
            (1, 1, 10, 5, 3, 7, 2, 2, 3, 9),
            (2, 2, None, None, None, None, 0, 1, 4, None),
            (3, None, None, None, None, None, 0, 0, None, None),
            (4, None, None, None, None, None, 0, 0, None, None),
        ]
        assert q.sqltext.count("LEFT JOIN LATERAL") == 1
        assert q.sqltext.count("SELECT") == 2, q.sqltext
    finally:
        python_people.db.rollback()


@pytest.mark.parametrize("options", [{}, {"where": "$id=:key", "key": 1},
                                     {"limit": 1}, {"limit": 1, "offset": 1}])
def test_winner_projection_keeps_selective_lookups(python_people, monkeypatch, options):
    args = dict(columns="$id,$by_product,$units", order_by="$id", **options)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", False)
    expected = python_people.query(**args).fetch()
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query(**args)
    assert q.fetch() == expected
    assert q.sqltext.count("LEFT JOIN LATERAL") == q.sqltext.count('"pg_temp"."sale"') == 1
    assert "DISTINCT ON" not in q.sqltext
    if "limit" in options:
        assert q.sqltext.index("LIMIT 1") < q.sqltext.index("LEFT JOIN LATERAL")


def test_winner_filters_and_repeated_measure(people):
    q = people.query("$id,$pick_left,$filtered_a,$filtered_b", where="$filtered_a > 0",
                     order_by="$filtered_a DESC,$id")
    plan = q.compiled
    assert q.sqltext.count("SELECT") == 3, q.sqltext
    assert q.sqltext.count('SUM("t0_t0"."units")') == 2
    assert q.fetch(row_factory=tuple, a=2, b=5) == [(1, 1, 10, None)]
    assert q.fetch(row_factory=tuple, a=5, b=2) == [(1, 2, 42, 42)]
    assert q.compiled is plan


def test_winner_expression_kept_scalar(people):
    q = people.query("$by_product,$adjusted", where="$id=1")
    assert q.fetch(row_factory=tuple) == [(1, 12)]
    assert q.sqltext.count("SELECT") >= 3


def test_winner_aggregate_belongs_to_its_own_ranking(python_people, monkeypatch):
    columns = "$id,$by_product,$units,$by_sale,@by_sale.amount AS value,$n_rows"
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", False)
    expected = python_people.query(columns, order_by="$id").fetch(row_factory=tuple)
    monkeypatch.setattr(python_people.db.compiler, "share_grouped_top", True)
    q = python_people.query(columns, order_by="$id")
    assert q.sqltext.count("DISTINCT ON") == 2
    assert q.sqltext.count("SELECT") == 3
    assert q.fetch(row_factory=tuple) == expected
    assert expected[0] == (1, 1, 10, 3, 5, 2)


def test_winner_aggregate_selective_derived_read(people):
    inner = people.query("$id,$by_product,$units,$n_rows")
    q = inner.query(where="$id=:selected", order_by="$id")
    assert q.sqltext.count("LEFT JOIN LATERAL") == 1
    assert q.sqltext.count('"pg_temp"."sale"') == 1
    assert q.fetch(row_factory=tuple, selected=1) == [(1, 1, 10, 2)]
    assert q.fetch(row_factory=tuple, selected=4) == [(4, None, None, 0)]


def test_equal_public_defaults_keep_independent_ranked_inputs(people):
    q = people.query("$id,$num_left,$num_right,$pick_left,$pick_right",
                     where="$id=:owner", owner=1, a=2, b=2, order_by="$id")
    plan = q.compiled
    assert tuple(q.fetch()[0]) == (1, 3, 3, 1, 1)
    assert tuple(q.fetch(b=5)[0]) == (1, 3, 1, 1, 2)
    assert tuple(q.fetch(a=None)[0]) == (1, 0, 3, None, 1)
    assert q.compiled is plan
