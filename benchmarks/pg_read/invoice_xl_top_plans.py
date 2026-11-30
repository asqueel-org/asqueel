"""Compare raw PostgreSQL forms for the same correlated top-1 reads on Invoice XL."""

import argparse
import gzip
import json
from pathlib import Path
from time import perf_counter_ns

from asqueel import AsqueelDb
from asqueel.contracts import CompiledQuery
from examples.test_invoice_pg import source
from invoice_xl import (
    ROOT,
    checkout_revision,
    columns,
    connect,
    elapsed,
    explain,
    fingerprint,
    quantiles,
)
from invoice_xl_cases import CUSTOMER, INVOICE, LINE
from invoice_xl_correlated import MIN_QTY, REGION, SINCE, add_formulas, build, oracle, sql_shape


def lateral(case):
    params = dict(min_qty=MIN_QTY)
    conditions = ["c.__del_ts IS NULL"]
    if case.endswith("nt"):
        conditions.append("c.state=%(region)s")
        params["region"] = REGION
    if case.startswith("corr_combined"):
        params["since"] = SINCE
        # Select customers with at least one hit and no gap in the period.
        for outer, inner in (("EXISTS", "EXISTS"), ("NOT EXISTS", "NOT EXISTS")):
            conditions.append(f"""{outer} (SELECT 1 FROM {INVOICE} i WHERE i.customer_id=c.id
                AND i.date>=%(since)s AND {inner} (SELECT 1 FROM {LINE} r
                WHERE r.invoice_id=i.id AND r.quantity>=%(min_qty)s))""")
    sql = f"""SELECT c.id,i.id AS invoice_id,r.id AS line_id,r.quantity FROM {CUSTOMER} c
        LEFT JOIN LATERAL (SELECT id FROM {INVOICE} WHERE customer_id=c.id
            ORDER BY date DESC NULLS LAST,id DESC LIMIT 1) i ON true
        LEFT JOIN LATERAL (SELECT id,quantity FROM {LINE} WHERE invoice_id=i.id AND quantity>=%(min_qty)s
            ORDER BY quantity DESC NULLS LAST,id DESC LIMIT 1) r ON true
        WHERE {" AND ".join(conditions)} ORDER BY c.id"""
    return sql, params


def run(output, runs):
    if runs < 1:
        raise ValueError("runs must be positive")
    owner = AsqueelDb(add_formulas(source()))
    db = owner.session()
    try:
        with connect() as conn:
            assert conn.info.dbname == "test_invoice_pg_xl"
            metadata = conn.execute("""SELECT current_database(),pg_current_snapshot()::text,
                current_setting('transaction_read_only'),current_setting('server_version'),
                current_setting('work_mem'),current_setting('transaction_isolation')""").fetchone()
            result = dict(
                revision=checkout_revision(ROOT),
                database=metadata[0],
                snapshot=metadata[1],
                read_only=metadata[2],
                server_version=metadata[3],
                work_mem=metadata[4],
                isolation=metadata[5],
                runs=runs,
                cases={},
            )
            for case in ("corr_top_nt", "corr_top_all", "corr_combined_nt", "corr_combined_all"):
                native = build(db, case, False).compiled
                sql_shape(native.sql, case)
                variants = {
                    "scalar": native,
                    "lateral": CompiledQuery(*lateral(case)),
                    "distinct_on": CompiledQuery(*oracle(case)),
                }
                checks = {}
                records = {}
                for name, q in variants.items():
                    with conn.execute(q.sql, dict(q.params)) as cur:
                        checks[name] = (columns(cur), fingerprint(cur.fetchall()))
                    records[name] = dict(
                        sql=q.sql, params=dict(q.params), fetch_ms=[], planning_ms=[], server_ms=[]
                    )
                assert checks["scalar"] == checks["lateral"] == checks["distinct_on"], (
                    case,
                    checks,
                )
                labels = list(variants)
                for cycle in range(runs):
                    for name in labels[cycle % 3 :] + labels[: cycle % 3]:
                        q = variants[name]
                        start = perf_counter_ns()
                        with conn.execute(q.sql, dict(q.params)) as cur:
                            rows = cur.fetchall()
                        duration = elapsed(start)
                        assert fingerprint(rows) == checks[name][1]
                        plan = explain(conn, q)
                        rec = records[name]
                        rec["fetch_ms"].append(duration)
                        rec["planning_ms"].append(plan["Planning Time"])
                        rec["server_ms"].append(plan["Execution Time"])
                        rec["plan"] = plan
                for rec in records.values():
                    rec["summary_ms"] = {
                        key: quantiles(rec[key]) for key in ("fetch_ms", "planning_ms", "server_ms")
                    }
                result["cases"][case] = dict(
                    columns=checks["scalar"][0], digest=checks["scalar"][1], variants=records
                )
                print(
                    case,
                    {
                        n: round(r["summary_ms"]["fetch_ms"]["median"], 3)
                        for n, r in records.items()
                    },
                    flush=True,
                )
            with gzip.open(output, "wt") as f:
                json.dump(result, f, default=str, indent=2)
    finally:
        owner.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--runs", default=9, type=int)
    args = parser.parse_args()
    run(args.output, args.runs)
