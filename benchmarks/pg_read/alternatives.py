"""Alternate PostgreSQL strategies, with a type and ordered-row oracle before timing."""

import argparse
import json
import statistics
from pathlib import Path
from time import perf_counter_ns

from measure import M, N, REFERENCE, elapsed, populate, query, recipe

# COUNT of int4 is int8, SUM(int4) is int8, and SUM(int8) is numeric.
# Restore the customer-level int8 types before the department-level SUM.
PARTIAL = """SELECT d.name,sum(g.n) AS n,sum(g.total) AS total FROM
    (SELECT cid,sum(n)::bigint AS n,sum(total)::bigint AS total FROM
      (SELECT cid,count(*) AS n,sum(amount) AS total FROM movement
         WHERE era=0 AND cid<=%(cut)s GROUP BY cid
       UNION ALL SELECT cid,count(*) AS n,sum(amount) AS total FROM movement
         WHERE era=1 AND cid<=%(cut)s GROUP BY cid) v GROUP BY cid) g
    JOIN people p ON p.id=g.cid JOIN department d ON d.id=p.dept
    GROUP BY d.name ORDER BY total DESC,d.name LIMIT 10"""
LATE_PREDICATE = (
    REFERENCE["composition"]
    .replace(" AND cid<=%(cut)s", "")
    .replace(") v GROUP BY cid", ") v WHERE cid<=%(cut)s GROUP BY cid")
)


PARENT_PAGE = REFERENCE["aggregates"] + " LIMIT 20"
EARLY_PAGE = """SELECT p.id,count(m.id) AS n,sum(m.amount) AS total
    FROM (SELECT id FROM people WHERE id<=%(cut)s ORDER BY id LIMIT 20) p
    LEFT JOIN movement m ON m.cid=p.id GROUP BY p.id ORDER BY p.id"""
# Both extra columns are unused above UNION ALL. Deduplicating set operations
# compare entire rows, so the same rewrite would be incorrect there.
WIDE_PROJECTION = REFERENCE["composition"].replace(
    "SELECT cid,amount FROM movement", "SELECT cid,amount,id,era FROM movement"
)


def checked(conn, sql, params):
    with conn.execute(sql, params) as cur:
        return [(c.name, c.type_code) for c in cur.description], cur.fetchall()


def observe(conn, cases, oracle, runs):
    results = {}
    for name, (sql, params) in cases.items():
        assert checked(conn, sql, params) == oracle, name
        results[name] = dict(sql=sql, params=params, samples_ms=[], fetch_ms=[])
    labels = list(cases)
    for cycle in range(runs + 1):
        for name in labels[cycle % len(labels) :] + labels[: cycle % len(labels)]:
            row = results[name]
            sql, params = cases[name]
            plan = conn.execute(
                "EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) " + sql, params
            ).fetchone()[0][0]
            start = perf_counter_ns()
            with conn.execute(sql, params) as cur:
                cur.fetchall()
            duration = elapsed(start)
            if cycle:
                row["samples_ms"].append(plan["Execution Time"])
                row["fetch_ms"].append(duration)
            row["plan"] = plan
    for row in results.values():
        row["server_median"] = statistics.median(row["samples_ms"])
        row["fetch_median"] = statistics.median(row["fetch_ms"])
    return results


def alternatives(db, family, cutoff, strategies):
    bound = dict(cut=cutoff)
    if family == "composition":
        compiled = query(db, family, cutoff).compiled
        return {
            "api": (compiled.sql, dict(compiled.params)),
            "group_after": (REFERENCE[family], bound),
            "group_in_branches": (PARTIAL, bound),
            "late_key_filter": (LATE_PREDICATE, bound),
            "wide_projection": (WIDE_PROJECTION, bound),
        }
    result = {}
    context = db.compiler.context_class
    shared = context.share_aggregates
    extended = db.compiler.extended_measures
    try:
        for strategy in strategies:
            # A full read can use GROUP BY instead of LATERAL in the default plan.
            context.share_aggregates = strategy != "scalar"
            db.compiler.extended_measures = extended if strategy == "default" else False
            if family == "parent_page":
                q = db.table("app.people").query(
                    "$id,@facts.aggregate(count() AS n,sum($amount) AS total)",
                    where="$id<=:cut",
                    cut=cutoff,
                    order_by="$id",
                    limit=20,
                )
            elif family == "unfiltered":
                q = db.table("app.people").query(
                    "$id,@facts.aggregate(count() AS n,sum($amount) AS total)", order_by="$id"
                )
            else:
                q = query(db, family, cutoff)
            compiled = q.compiled
            result[strategy] = (compiled.sql, dict(compiled.params))
    finally:
        context.share_aggregates = shared
        db.compiler.extended_measures = extended
    if family == "parent_page":
        result.update(group_all=(PARENT_PAGE, bound), early_page=(EARLY_PAGE, bound))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument(
        "--strategies",
        nargs="+",
        choices=["scalar", "lateral", "default"],
        default=["scalar", "lateral", "default"],
    )
    parser.add_argument(
        "--families",
        nargs="+",
        default=["aggregates", "q01", "composition", "unfiltered", "parent_page"],
    )
    args = parser.parse_args()
    owner = recipe()
    db = owner.open() if hasattr(owner, "open") else owner.session()
    db.execute("SELECT 1").close()
    conn = db._connection_state["connection"]
    populate(conn)
    data = {}
    for profile in ("indexed", "skew_no_index"):
        if profile == "skew_no_index":
            # Include a high fan-out parent and missing parents. Limit the full
            # scan to a smaller fixture: a scalar plan scans the child per parent.
            conn.execute("DELETE FROM movement WHERE id>6000")
            conn.execute("DELETE FROM people WHERE id>512")
            conn.execute("UPDATE movement SET cid=CASE WHEN id%3=0 THEN 1 ELSE 1+id%480 END")
            conn.execute("DROP INDEX pg_temp.movement_cid_era_amount_idx")
            conn.execute("ANALYZE movement")
            conn.execute("ANALYZE people")
        width = N if profile == "indexed" else 512
        for family in args.families:
            for cut in [width] if family == "unfiltered" else [1, 32, width]:
                reference = (
                    PARENT_PAGE
                    if family == "parent_page"
                    else REFERENCE["aggregates" if family == "unfiltered" else family]
                )
                oracle = checked(conn, reference, dict(cut=cut))
                key = f"{profile}:{family}:{cut}"
                data[key] = observe(
                    conn, alternatives(db, family, cut, args.strategies), oracle, args.runs
                )
                print(
                    key, {k: round(v["server_median"], 3) for k, v in data[key].items()}, flush=True
                )
    args.output.write_text(
        json.dumps(
            dict(indexed_parents=N, indexed_facts=M, runs=args.runs, cases=data),
            indent=2,
            default=str,
        )
        + "\n"
    )
    db.closeConnection()
    owner.close()


if __name__ == "__main__":
    main()
