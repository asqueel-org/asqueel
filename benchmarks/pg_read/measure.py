"""Measure complete Asqueel reads against verified PostgreSQL results. Uses session-local tables."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import platform
import statistics
import subprocess
from time import perf_counter_ns

import psycopg
import asqueel
from asqueel import AsqueelDb, SqlDatabaseConfig

N = 12000
M = 120000
FAMILIES = ("simple", "aggregates", "q01", "composition")
REFERENCE = {
    "simple": "SELECT id,dept FROM people WHERE id<=%(cut)s ORDER BY id LIMIT 20",
    "aggregates": """SELECT p.id,count(m.id) AS n,sum(m.amount) AS total FROM people p
        LEFT JOIN movement m ON m.cid=p.id WHERE p.id<=%(cut)s GROUP BY p.id ORDER BY p.id""",
    "q01": """SELECT p.id,count(m.id) AS n,coalesce(sum(m.amount),0) AS total FROM people p
        LEFT JOIN movement m ON m.cid=p.id WHERE p.id<=%(cut)s GROUP BY p.id
        HAVING count(m.id)>=5 ORDER BY total DESC,p.id LIMIT 20""",
    "composition": """SELECT d.name,sum(g.n) AS n,sum(g.total) AS total FROM
        (SELECT cid,count(*) AS n,sum(amount) AS total FROM
         (SELECT cid,amount FROM movement WHERE era=0 AND cid<=%(cut)s UNION ALL
          SELECT cid,amount FROM movement WHERE era=1 AND cid<=%(cut)s) v GROUP BY cid) g
        JOIN people p ON p.id=g.cid JOIN department d ON d.id=p.dept
        GROUP BY d.name ORDER BY total DESC,d.name LIMIT 10""",
}


def recipe():
    config = SqlDatabaseConfig()
    node = config.source.db("postgres", implementation="postgres")
    node.connection("main", dsn="application_name=asqueel_pg_read_benchmark")
    pkg = node.packages().package("app", sqlschema="pg_temp", sqlprefix=False)
    dept = pkg.table("department", pkey="id")
    dept.column("id", dtype="I")
    dept.column("name", dtype="T")
    people = pkg.table("people", pkey="id")
    people.column("id", dtype="I")
    people.column("alt", dtype="I")
    people.column("dept", dtype="I").relation("app.department.id")
    movement = pkg.table("movement", pkey="id")
    for field in ("id", "amount", "era"):
        movement.column(field, dtype="I")
    movement.column("cid", dtype="I").relation("app.people.id", relation_name="facts")
    for name, columns in [("n", "count(*)"), ("total", "coalesce(sum($amount),0)")]:
        people.formulaColumn(
            name,
            select=dict(table="app.movement", columns=columns, where="$cid=#THIS.id"),
            dtype="L",
        )
    return AsqueelDb(config)


def populate(conn):
    conn.execute("SET jit=off")
    conn.execute("CREATE TEMP TABLE people(id integer PRIMARY KEY, alt integer, dept integer)")
    conn.execute("CREATE TEMP TABLE department(id integer PRIMARY KEY,name text)")
    conn.execute(
        "CREATE TEMP TABLE movement(id integer PRIMARY KEY,cid integer,era integer,amount integer)"
    )
    conn.execute("INSERT INTO department SELECT i,'Dept '||i FROM generate_series(0,46) AS i")
    conn.execute(f"INSERT INTO people SELECT i,1+i%{N},i%47 FROM generate_series(1,{N}) AS i")
    conn.execute(f"""INSERT INTO movement SELECT i,1+i%11520,(i%7<3)::integer,
                 CASE WHEN i%13<>0 THEN (i*37)%211-50 END FROM generate_series(1,{M}) AS i""")
    conn.execute("CREATE INDEX ON movement(cid,era) INCLUDE (amount)")
    for table in ("movement", "people", "department"):
        conn.execute("ANALYZE " + table)
    conn.prepare_threshold = None


def query(db, family, cut):
    tbl = db.table("app.people")
    if family == "simple":
        return tbl.query("$id,$dept", where="$id<=:cut", cut=cut, order_by="$id", limit=20)
    if family == "aggregates":
        return tbl.query(
            "$id,@facts.aggregate(count() AS n,sum($amount) AS total)",
            where="$id<=:cut",
            cut=cut,
            order_by="$id",
        )
    if family == "q01":
        return tbl.query(
            "$id,$n,$total",
            where="$n>=5 AND $id<=:cut",
            cut=cut,
            order_by="$total DESC,$id",
            limit=20,
        )
    tbl = db.table("app.movement")

    def branch(era):
        return tbl.query("$cid,$amount", where="$era=:era AND $cid<=:cut", era=era, cut=cut)

    rows = branch(0) | branch(1)
    totals = rows.query("$cid,count(*) AS n,sum($amount) AS total", group_by="$cid")
    return totals.query(
        "@cid.@dept.name AS name,sum($n) AS n,sum($total) AS total",
        group_by="@cid.@dept.name",
        order_by="sum($total) DESC,@cid.@dept.name",
        limit=10,
    )


def elapsed(start):
    return (perf_counter_ns() - start) / 1e6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--baseline", action="store_true", help="use SQL oracle for not-yet-public composition"
    )
    parser.add_argument("--runs", type=int, default=9)
    args = parser.parse_args()
    owner = recipe()
    db = owner.open() if hasattr(owner, "open") else owner.session()
    db.execute("SELECT 1").close()
    conn = db._connection_state["connection"]
    populate(conn)
    result = dict(
        revision=subprocess.check_output(
            ["git", "-C", str(Path(asqueel.__file__).parent), "rev-parse", "HEAD"], text=True
        ).strip(),
        python=platform.python_version(),
        runs=args.runs,
        warmups=1,
        cache="warm, single client",
        fixture_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        version=conn.execute("SELECT version()").fetchone()[0],
        driver=psycopg.__version__,
        machine=platform.machine(),
        parents=N,
        facts=M,
        generator="measure.py modular arithmetic v1",
        work_mem=conn.execute("SHOW work_mem").fetchone()[0],
        jit="off",
        prepare_threshold=None,
        cases={},
    )
    for family in FAMILIES:
        for cutoff in (1, 32, N):
            key = f"{family}-{cutoff}"
            reference = REFERENCE[family]
            params = {"cut": cutoff}
            with conn.execute(reference, params) as oracle:
                expected = oracle.fetchall()
                expected_types = [(column.name, column.type_code) for column in oracle.description]
            raw = family == "composition" and args.baseline
            samples = {
                k: []
                for k in (
                    "compile",
                    "reuse",
                    "planning",
                    "server",
                    "driver_first",
                    "driver_fetch",
                    "named_first",
                    "end_to_end",
                )
            }
            for cycle in range(args.runs + 1):
                start = perf_counter_ns()
                if raw:
                    sql = reference
                else:
                    q = query(db, family, cutoff)
                    c = q.compiled
                    sql, params = c.sql, dict(c.params)
                compile_time = elapsed(start)
                if not raw:
                    start = perf_counter_ns()
                    assert q.compiled is c
                    reuse = elapsed(start)
                plan = conn.execute(
                    "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql, params
                ).fetchone()[0][0]
                start = perf_counter_ns()
                with conn.execute(sql, params) as cur:
                    assert [
                        (col.name, col.type_code) for col in cur.description
                    ] == expected_types, key
                    first = cur.fetchone()
                    first_ms = elapsed(start)
                    actual = ([first] if first is not None else []) + cur.fetchall()
                driver_ms = elapsed(start)
                assert actual == expected, key
                start = perf_counter_ns()
                with conn.cursor(name="asq_measure_first") as streaming:
                    streaming.execute(sql, params)
                    first_streaming = streaming.fetchone()
                    named_ms = elapsed(start)
                assert first_streaming == (expected[0] if expected else None), key
                start = perf_counter_ns()
                fetched = (
                    conn.execute(sql, params).fetchall()
                    if raw
                    else [tuple(r) for r in query(db, family, cutoff).fetch()]
                )
                end_ms = elapsed(start)
                assert fetched == expected, key
                if cycle:
                    if not raw:
                        samples["compile"].append(compile_time)
                        samples["reuse"].append(reuse)
                    for k, v in [
                        ("planning", plan["Planning Time"]),
                        ("server", plan["Execution Time"]),
                        ("driver_first", first_ms),
                        ("driver_fetch", driver_ms),
                        ("named_first", named_ms),
                        ("end_to_end", end_ms),
                    ]:
                        samples[k].append(v)
            medians = {k: round(statistics.median(v), 4) for k, v in samples.items() if v}
            result["cases"][key] = dict(
                path="SQL oracle" if raw else "table.query",
                sql=sql,
                params=params,
                rows=len(expected),
                column_types=expected_types,
                row_hash=sha256(repr(expected).encode()).hexdigest(),
                samples_ms=samples,
                median_ms=medians,
                plan=plan,
            )
            print(key, medians, flush=True)
    args.output.write_text(json.dumps(result, indent=2, default=str) + "\n")
    db.closeConnection()
    owner.close()


if __name__ == "__main__":
    main()
