# PostgreSQL read benchmark

The [PostgreSQL 17.7 fixture report](risultati.md) and the [Invoice PostgreSQL XL report](invoice-xl.md) include the measured results, reproduction commands and archived plans.

The [nested correlated Invoice XL report](invoice-xl-correlated.md) measures two-level EXISTS, negation, deterministic top-1 and numeric aggregates.

Run from the Python repository with its development dependencies installed.
Set the usual libpq variables for a dedicated test database. Both programs use
session-local temporary tables. They set JIT off, disable automatic prepared
statements and analyze their fixture before taking measurements.

~~~sh
export PGHOST=/path/to/socket PGPORT=5432 PGDATABASE=asq_bench PGUSER=postgres
PYTHONPATH=src python benchmarks/pg_read/measure.py final.json
PYTHONPATH=src python benchmarks/pg_read/alternatives.py alternatives.json
~~~

To measure the previous API with the same harness, point Python at a separate
checkout of its exact revision. The revision recorded in the JSON comes from
the imported Python package.

~~~sh
git worktree add --detach /tmp/asqueel-before 4bda35d056e50df6a113828f4de9c04efd4d8fb8
PYTHONPATH=/tmp/asqueel-before/src python benchmarks/pg_read/measure.py baseline.json --baseline
~~~

The indexed fixture has 12,000 parents and 120,000 movements in two branches.
The generator uses modular arithmetic, includes NULL amounts, and leaves 480
parents without children. The alternative-strategy run also builds a second,
skewed fixture of 512 parents and 6,000 movements with no correlation index.
The manifest, ordered row hashes, names, PostgreSQL type OIDs, SQL, bound
values, individual samples and EXPLAIN ANALYZE JSON accompany the results.

The main run records nine warm samples after a warm-up at each cutoff. It
checks every result against independent SQL, including its ordered rows and
column types. The old API cannot compose SELECTs. Its composition measurements
therefore represent the handwritten SQL only.

* **compile** creates a new query and gets its compiled SQL without I/O.
  **reuse** reads the same already-compiled object.
* **planning** and **server** come from a separate EXPLAIN ANALYZE with
  BUFFERS and TIMING OFF.
* **driver_first** uses a regular psycopg cursor and includes client buffering.
  **named_first** measures declaration and fetch of one row from a server-side
  cursor. **driver_fetch** consumes all results through the regular cursor.
* **end_to_end** builds a fresh query and fetches every application row
  through the public API. The old SQL-only composition uses direct psycopg.

The strategy run checks identical column OIDs and rows before timing and
rotates variant order on every repetition. Pass `--families` and
`--strategies` to reproduce a subset. All elapsed times are milliseconds.
