"""Compare two Python checkouts on one exported read-only PostgreSQL snapshot."""

import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import date
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
from time import perf_counter_ns

import psycopg
from psycopg import sql

import invoice_xl_cases
import invoice_xl_correlated

SUITES = {"original": invoice_xl_cases, "correlated": invoice_xl_correlated}

ROOT = Path(__file__).resolve().parents[2]
BASELINES = {
    "original": "4bda35d056e50df6a113828f4de9c04efd4d8fb8",
    "before-cross-table": "93bc007248115bf8b95507d344063fb71ca1afe9",
}
FIXED_ENV = dict(workdate=date(2025, 12, 31), locale="en")


def checkout_revision(path):
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


def elapsed(start):
    return (perf_counter_ns() - start) / 1e6


def connect():
    # In addition to client-side read_only, every transaction starts read-only on
    # the server, including any transaction reopened after an execution error.
    conn = psycopg.connect(
        "",
        application_name="asqueel_invoice_xl_read",
        options="-c default_transaction_read_only=on -c jit=off -c statement_timeout=120000",
    )
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    conn.prepare_threshold = None
    return conn


def fingerprint(rows):
    # repr(tuple) retains Python types (including Decimal scale, dates and None).
    # Hash equal-length row hashes to preserve row boundaries and multiplicity.
    hashes = []
    nulls = Counter()
    for row in rows:
        values = tuple(row)
        hashes.append(sha256(repr(values).encode()).digest())
        nulls.update(i for i, value in enumerate(values) if value is None)
    return dict(
        rows=len(hashes),
        distinct=len(set(hashes)),
        ordered_sha256=sha256(b"".join(hashes)).hexdigest(),
        multiset_sha256=sha256(b"".join(sorted(hashes))).hexdigest(),
        nulls={str(i): n for i, n in sorted(nulls.items())},
    )


def columns(cursor):
    return [[c.name, c.type_code] for c in cursor.description]


def explain(conn, statement):
    return conn.execute(
        "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + statement.sql,
        dict(statement.params),
    ).fetchone()[0][0]


def worker(baseline, snapshot, suite):
    import asqueel
    from asqueel import AsqueelDb
    from examples.test_invoice_pg import source

    corpus = SUITES[suite]
    recipe = source()
    if suite == "correlated":
        corpus.add_formulas(recipe)
    owner = AsqueelDb(recipe)
    db = owner.session() if baseline else owner.open()
    db.currentEnv.update(FIXED_ENV)
    with connect() as conn:
        conn.execute(sql.SQL("SET TRANSACTION SNAPSHOT {}").format(sql.Literal(snapshot)))
        db._connection_state["connection"] = conn
        info = conn.execute(
            "SELECT current_database(),current_setting('transaction_read_only'),pg_current_snapshot()::text"
        ).fetchone()
        print(
            json.dumps(
                dict(
                    revision=checkout_revision(Path(asqueel.__file__).parent),
                    database=info[0],
                    read_only=info[1],
                    snapshot=info[2],
                )
            ),
            flush=True,
        )
        try:
            for line in sys.stdin:
                command, case = json.loads(line)
                if command == "stop":
                    break
                start = perf_counter_ns()
                q = corpus.build(db, case, baseline)
                statement = q.compiled
                compile_ms = elapsed(start)
                rows = q.fetch()
                total_ms = elapsed(start)
                row_type = type(rows[0]).__name__ if rows else None
                assert row_type in (None, "NamedList"), row_type
                digest = fingerprint(rows)
                del rows
                plan = explain(conn, statement)
                reply = dict(
                    digest=digest,
                    compile=compile_ms,
                    end_to_end=total_ms,
                    fetch=total_ms - compile_ms,
                    planning=plan["Planning Time"],
                    server=plan["Execution Time"],
                )
                if command == "inspect":
                    with conn.execute(statement.sql, dict(statement.params)) as cur:
                        reply["columns"] = columns(cur)
                    if suite == "correlated":
                        reply["correlation_tree"] = corpus.sql_shape(statement.sql, case)
                    reply.update(
                        sql=statement.sql,
                        params=dict(statement.params),
                        plan=plan,
                        row_type=row_type,
                    )
                print(json.dumps(reply, default=str), flush=True)
        finally:
            db.rollback()
            owner.close()


class Reader:
    def __init__(self, path, baseline, snapshot, suite):
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join([str(path / "src"), str(path)]),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "worker",
                "old" if baseline else "new",
                snapshot,
                suite,
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=path,
        )
        self.info = self.receive()

    def receive(self):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"Benchmark worker stopped with code {self.process.poll()}")
        return json.loads(line)

    def read(self, command, case):
        print(json.dumps([command, case]), file=self.process.stdin, flush=True)
        return self.receive()

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
        self.process.wait()


def manifest(conn):
    tables = [
        "customer",
        "invoice",
        "invoice_row",
        "product",
        "state",
        "customer_type",
        "vat_type",
        "payment_type",
    ]
    dimensions = {}
    for t in tables:
        q = sql.SQL(
            "SELECT count(*),count(*) FILTER(WHERE __del_ts IS NOT NULL) FROM invc.{}"
        ).format(sql.Identifier("invc_" + t))
        n, deleted = conn.execute(q).fetchone()
        dimensions[t] = dict(rows=n, deleted=deleted)
    settings = {
        k: conn.execute(sql.SQL("SHOW {}").format(sql.Identifier(k))).fetchone()[0]
        for k in [
            "server_version",
            "transaction_isolation",
            "transaction_read_only",
            "work_mem",
            "shared_buffers",
            "max_parallel_workers_per_gather",
            "jit",
            "TimeZone",
            "statement_timeout",
            "random_page_cost",
        ]
    }
    cols = conn.execute("""SELECT table_name,column_name,data_type FROM information_schema.columns
                       WHERE table_schema='invc' ORDER BY table_name,ordinal_position""").fetchall()
    indexes = conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname='invc' ORDER BY indexname"
    ).fetchall()
    return dict(
        database=conn.info.dbname,
        bytes=conn.execute("SELECT pg_database_size(current_database())").fetchone()[0],
        tables=dimensions,
        columns=cols,
        indexes=[row[0] for row in indexes],
        settings=settings,
        postgres=conn.execute("SELECT version()").fetchone()[0],
        python=platform.python_version(),
        psycopg=psycopg.__version__,
        platform=platform.platform(),
        environment=FIXED_ENV,
        prepare_threshold=None,
    )


def quantiles(samples):
    lo, _, hi = (
        statistics.quantiles(samples, n=4, method="inclusive") if len(samples) > 1 else samples * 3
    )
    return dict(median=statistics.median(samples), q1=lo, q3=hi)


def run(args):
    corpus = SUITES[args.suite]
    case_list = args.cases or list(corpus.CASES)
    if not set(case_list).issubset(corpus.CASES):
        raise ValueError(
            f"Unknown case for suite {args.suite}: {set(case_list) - set(corpus.CASES)}"
        )
    if args.runs < 1:
        raise ValueError("--runs must be positive")
    with ExitStack() as resources:
        server = resources.enter_context(connect())
        assert server.info.dbname == "test_invoice_pg_xl", server.info.dbname
        snapshot, visible = server.execute(
            "SELECT pg_export_snapshot(),pg_current_snapshot()::text"
        ).fetchone()
        readers = {}
        for name, path in [("old", args.baseline.resolve()), ("new", ROOT)]:
            reader = Reader(path, name == "old", snapshot, args.suite)
            resources.callback(reader.close)
            assert (
                reader.info["database"] == server.info.dbname and reader.info["read_only"] == "on"
            )
            assert reader.info["snapshot"] == visible
            readers[name] = reader
        assert readers["old"].info["revision"] == BASELINES[args.comparison], readers["old"].info
        data = dict(
            suite=args.suite,
            comparison=args.comparison,
            manifest=manifest(server),
            versions={k: r.info for k, r in readers.items()},
            snapshot=snapshot,
            runs=args.runs,
            warmups=1,
            cases={},
        )
        if args.suite == "correlated":
            data["edge_counts"] = corpus.diagnostic(server)
        # Gate the whole corpus before admitting any timings into the result.
        for case in case_list:
            raw, params = corpus.oracle(case)
            with server.execute(raw, params) as c:
                shape = columns(c)
                digest = fingerprint(c.fetchall())
            variants = {}
            for name, reader in readers.items():
                info = reader.read("inspect", case)
                if (digest, shape) != (info["digest"], info["columns"]):
                    raise AssertionError(
                        f"Parity mismatch in {case} {name}: {(digest, shape)} != {(info['digest'], info['columns'])}"
                    )
                variants[name] = {key: info[key] for key in ("sql", "params", "plan", "row_type")}
                if "correlation_tree" in info:
                    variants[name]["correlation_tree"] = info["correlation_tree"]
                variants[name]["samples_ms"] = {
                    k: [] for k in ("compile", "planning", "server", "fetch", "end_to_end")
                }
            data["cases"][case] = dict(
                oracle=raw, oracle_params=params, digest=digest, columns=shape, variants=variants
            )
            print("parity", case, digest["rows"], flush=True)
        # In each case half the measured rounds run old first, half new first.
        for c, case in enumerate(case_list):
            record = data["cases"][case]
            for rep in range(args.runs):
                order = ("old", "new") if (c + rep) % 2 == 0 else ("new", "old")
                for name in order:
                    info = readers[name].read("measure", case)
                    if record["digest"] != info["digest"]:
                        raise AssertionError(f"Changed result at {case} {name} sample {rep}")
                    samples = record["variants"][name]["samples_ms"]
                    for k in samples:
                        samples[k].append(info[k])
            for variant in record["variants"].values():
                variant["summary_ms"] = {k: quantiles(v) for k, v in variant["samples_ms"].items()}
            print(
                "measured",
                case,
                [
                    round(v["summary_ms"]["end_to_end"]["median"], 3)
                    for v in record["variants"].values()
                ],
                flush=True,
            )
        with gzip.open(args.output, "wt") as output:
            json.dump(data, output, default=str, indent=2)


if __name__ == "__main__":
    if sys.argv[1:2] == ["worker"]:
        worker(sys.argv[2] == "old", sys.argv[3], sys.argv[4])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--baseline", required=True, type=Path)
        parser.add_argument("--comparison", choices=tuple(BASELINES), default="original")
        parser.add_argument("--output", required=True, type=Path)
        parser.add_argument("--runs", default=8, type=int)
        parser.add_argument("--suite", choices=tuple(SUITES), default="original")
        parser.add_argument("--cases", nargs="+")
        run(parser.parse_args())
