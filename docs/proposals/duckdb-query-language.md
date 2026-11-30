# Query language ideas from the DuckDB backend

These proposals concern query semantics shared with other runtimes. The Python
adapter can already execute the native SQL examples on DuckDB 1.5.3. The public
Asqueel grammar remains the one in the [query guide](../guide/queries.md).

## 1. Parquet as a named read-only source

An application with an event archive should be able to query the archive with
the same logical columns, filters and aggregates it uses for a table. Declare
a logical name, its columns and a trusted Parquet file or dataset in the
model. The existing call could then be
`db.table('analytics.events').query('$device, SUM($value) AS total', group_by='$device')`.
The new element would describe where rows come from. The caller would keep
using the existing query language.

On DuckDB the source would compile to `read_parquet(:file)`, with ordinary
predicates and projections. The driver test read a file with rows
`(1,10), (1,20), (2,50)`; filtering on device 1 returned a sum of 30.
A first implementation could require an explicit schema and a local file,
and reject writes. File discovery, schema union and evolution would need their
own contracts. Other adapters could implement an explicit external-table
provider or report the missing capability. An SQL table function as a row
source extends the [original plan for composable FROM sources](../../roadmap/08_query_language_analysis.md).

[DuckDB Parquet scans and pushdown](https://duckdb.org/docs/stable/data/parquet/overview)

## 2. The last matching observation before an event

Joining a trade at time T to the latest price at or before T has a precise
result: at most one price for that trade, with NULL for an unmatched trade.
The [virtual-relation plan](../design/41-deferred-features.md) already records
per-parent order and limit as deferred. Reopen that contract before adding
a second public spelling for the same operation.

```sql
SELECT m.t, p.value FROM measurements AS m
ASOF LEFT JOIN prices AS p ON m.symbol = p.symbol AND m.t >= p.t
```

For one symbol, events at 8, 10 and 12 against prices of 1 at 9 and 2 at 11
yielded NULL, 1 and 2. Require uniqueness on the right-hand key and timestamp
or an explicit, deterministic tie-breaker applied first. A common logical
relation could compile to a native ASOF join on DuckDB, and to an ordered
correlated lookup on another backend once the same tests pass there.

[DuckDB ASOF joins](https://duckdb.org/docs/stable/sql/query_syntax/from#as-of-joins)

## 3. Fixed-width time buckets

A monitoring query already has a workable DuckDB spelling. The projection
`time_bucket(INTERVAL '15 minutes', $observed_at) AS bucket` can be used with
the usual grouping and `COUNT(*)`. On an unzoned timestamp, 10:14:59 went to
10:00 and 10:15:00 went to 10:15. A portable function would need an explicit
origin and rules for timestamp type, elapsed versus calendar intervals, time
zone and daylight-saving boundaries. A dialect expression works for today's
DuckDB-only report. A common typed function becomes useful when the same
report is needed across databases and fixture results agree.

[DuckDB timestamp functions](https://duckdb.org/docs/stable/sql/functions/timestamp)
