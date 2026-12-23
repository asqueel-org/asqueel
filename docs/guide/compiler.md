# Compile queries without executing them

Asqueel compiles reads with Rust by default and optimizes PostgreSQL queries.
Select `read_compiler="rust_raw"` to inspect unoptimized SQL or
`read_compiler="python"` to use the Python compiler described below.

When you edit a declared column's attributes, including a nested formula
parameter, each native compiler refreshes its model on the next compilation.
Create a new query to see the change. Previously compiled queries keep their
original parameters. Rebuild the model for structural changes.

You can bind a Python `datetime.time` directly. PostgreSQL receives a typed
time value, including microseconds and any fixed UTC offset.

The Python compiler uses `QueryCompiler` and its PostgreSQL subclass
`PostgresQueryCompiler` for [composed reads](queries.md#compose-reads).
`AsqueelDb(source)` renders
the composed recipe into itself and constructs the hierarchical `DbModel`. Its tables own the operational `SqlTable` objects; relations are
resolved from the model's `relations` branch.

```python
from asqueel import AsqueelDb, SqlDatabaseConfig

source = SqlDatabaseConfig()
root = source.source.db('example', implementation='sqlite')
root.connection('main', database=':memory:')
table = root.packages().package('sales', sqlschema='main').table('invoice', pkey='id')
table.column('id', dtype='L')
table.column('total', dtype='N')

db = AsqueelDb(source)
query = db.table('sales.invoice').query(
    '$id,$total', where='$total >= :minimum', minimum=100,
)
compiled = query.compiled
sql, kwargs = compiled.sql, dict(compiled.params)
```

This example opens no connection. Compilation uses the environment current at
`.compiled`, `.fetch()` or `.count()`. The query can be reused without sharing
parameter manglers or table aliases between compilations.

## Compilation boundaries

1. `QueryCompiler.plan_select()` resolves fields, relations, formulas and
   parameters into `SqlCompiledQuery`, following the legacy recursion.
2. `SqlCompiledQuery.get_sqltext(adapter)` delegates clause assembly to
   `adapter.compileSql()`.
3. `QueryCompiler.compile_plan()` prepares the SQL and kwargs through
   `driver.prepare_sql()` and returns `CompiledQuery` with result metadata.
4. `db.execute(compiled)` executes on the owning connection and transaction.

`QueryCompiler.select()` combines steps 1–3. `plan_count()` and `count()` use the
legacy count algorithm. `QueryCompiler.compose_select()` compiles a query on a
query and the set operators with the same algorithm on every backend.
`db.compiler` returns the compiler of the database adapter:
`adapter.read_compiler(model, db)`. With the adapter from
`asqueel.adapters.postgres`, `SqlDbAdapter(None).read_compiler(model, None)`
returns a `PostgresQueryCompiler` that compiles for PostgreSQL and psycopg
without a database.

There is no `QueryPlan`, SQL `Fragment`, scanner-based SELECT compiler or
`driver.prepare(SqlStatement)` path. DML is developed separately and does not
belong in this SELECT compiler. Raw SQL can use the same `prepare_sql` /
`db.execute` execution boundary.

## PostgreSQL plans

PostgreSQL enables both optimizations by default. To compare with the
previous plans, turn them off on the session's compiler before building a
fresh query. An existing compiled statement keeps its SQL.

```python
db.compiler.extended_measures = False
db.compiler.share_grouped_top = False
```

`extended_measures` combines compatible aggregates over the same physical
key. It can group by the foreign key for a full read or an aggregate ranking.
A parent filter or a simple page keeps the lookup correlated. Supported
inverse filters include ISO date bounds and a comparison with a per-parent
`AVG($field)` or `SUM / NULLIF(COUNT(*), 0)` threshold. A shared AVG must
read the same unfiltered relation. It still ignores NULL values. Empty
groups preserve zero counts and null sums.

`share_grouped_top` reuses a group key selected by descending sum and then
ascending key with `LIMIT 1`. A relation can join on the selected key.
The same group can project dependent aggregates over other fields.
For example, to find the product with the highest revenue per customer
and return its quantity, a single lateral lookup can group by product,
order by `SUM($tot_price) DESC, $product_id` and also compute `SUM($quantity)`.
Two rankings across joined tables can use separate
`DISTINCT ON` queries for a full read. These options do not add a new
relation syntax.

Both options accept simple comparisons such as
`$customer_id=#THIS.id AND $total>=:minimum`. The compiler compares the
physical correlation and ordered predicates before sharing a source.
Local scalar constants declared in subquery `sqlparams` can match by type
and value even when their generated names differ. Public and environment
parameters match by name. Two inputs `:a` and `:b` remain independent
when their defaults coincide, so a later `fetch(b=500)` is safe.
A dependent aggregate must use the same source, joins, parent key and
restrictions, followed by equality between the group key and the chosen key.
The compiler recognizes `COUNT(*)`, `COUNT($field)`, `MIN`, `MAX`, `AVG`
and `SUM` of supported physical columns. If no group exists or the selected
key is NULL, equality matches no rows. Counts return zero and the other
aggregates return NULL. A different sum or average over an unconstrained
numeric column stays separate to avoid overflow on losing groups. Additional
expressions such as `SUM($quantity * $price)` also stay separate.

On PostgreSQL either option enables reuse of repeated scalar expressions
and [existence tests](queries.md#reuse-an-existence-test). Turning both off
retains the earlier sharing of basic correlated aggregates. The registry
is local to one SELECT on every adapter. It compares resolved SQL and
binding identities before reusing a test. The adapter supplies the SQL
for boolean values in a result column or sort key.

For a projected test used in a disjunction, the registry can build an
inner SELECT with the flag and the parent fields needed outside. It moves
only independent, mandatory conditions inside. It keeps negated groups
and disjunctions intact. MySQL and DuckDB accept the plain derived table.
PostgreSQL adds `OFFSET 0` and SQLite adds `LIMIT -1 OFFSET 0` to prevent
flattening the two levels. SQL Server uses `CROSS APPLY`.

The derived strategy requires a simple projection without joins, grouping,
locking or `DISTINCT`. The registry skips it for unrecognized predicates
and nested sources. With a limit or offset it also requires the first
sort key to be a shared flag. The outer query retains the original page.

Use matching database types and equality semantics on both sides of each
relation. Grouping a case-insensitive child key can merge values that compare
differently with a case-sensitive parent key. Comparing large integer keys to
floating-point values can invalidate the one-row lookup required by pagination.
The compiler keeps T keys correlated, excludes null correlation keys from
grouped scans and avoids paging before lookups with mixed integer and floating
point keys. A grouped plan can evaluate more rows than a correlated lookup. Check numeric
ranges and guard division in expressions on views, including rows outside
the final selection.

### Page the parent rows before evaluating formulas

When the parent filter and sort use only physical parent fields, the
PostgreSQL optimizer can place them with `LIMIT` and `OFFSET` in a separate
SELECT. It computes the projected aggregates and top-1 lookups for those rows
and repeats the ordering outside the joins. The inner projection includes
hidden sort and correlation keys. A deferred relation lookup must be a simple
left join to the target's physical primary key.

The compiler can also cap the base SELECT at `limit + offset` through a
chain of plain field projections when the outer ordering includes the
primary key. The outer SELECT still applies its own offset and limit.
A filter in a consuming query favors correlated lookups over a global
preaggregation, even when the base query has no filter.

A limit on a set result stays outside `UNION`, `UNION ALL`, `INTERSECT`
and `EXCEPT`. Limits declared on a branch apply to that branch.
Grouping, distinct rows, locks, opaque expressions and orderings that
depend on a formula prevent the parent-only rewrite. A ranking that needs
the formula can still share it before sorting.

## Fields, relations and projections

The agreed references are `$column` and `@relation.column`. Logical quoted-field
syntax and advanced wildcards are not supported. `*` expands physical columns,
followed by declared static virtual columns. It omits X fields unless
`bagFields=True` or `for_update=True`. An explicit projection stays explicit.

When a complete sort expression matches a computed column in the same SELECT,
the compiler can order by its position. For example, `columns="$id,$qty*$price AS total"`
with `order_by="$qty*$price DESC"` can produce `ORDER BY 2 DESC`. The match uses
resolved fields and parameter identities. Two different input parameters stay
independent even when their initial values agree. Unknown functions and raw
subqueries keep their original sort expressions.

Relations toward one use the legacy join resolution and aliases. A to-many
relation operation is written `@relation.operation(...)`. Dispatch looks for
`many_operation` and raises `UnsupportedFeatureError` when it is absent. The handlers
`aggregate()` dispatches to `many_aggregate`.
`many_aggregate` and `many_exists` share the relation correlation and virtual filters.
The latter emits a correlated `EXISTS` with a constant projection. Its optional
predicate resolves fields and parameters inside the child SELECT. See
[existence predicates](queries.md#filter-by-related-rows-with-exists) and
[aggregates](queries.md#aggregate-related-rows-with-aggregate).

Native SQL formulas, aliases, dependencies, formula parameters, supported macros,
subqueries and bagItemColumn retain the tested legacy behavior. SQLite does not
emulate PostgreSQL XPath or JSON/XML aggregate formulas.

A compiled model query records unbound placeholders in `missing_parameters`.
The driver's prepared mapping can contain `None` for these names. Execution
requires a value for each one, including an explicit `None` for SQL NULL.
Raw SQL passed to `db.execute()` keeps its legacy defaults. Symbolic WHERE
parameters follow legacy `embedFieldPars`; see [queries](queries.md#symbolic-parameters-and-external-values)
for external values and the existing escape convention.

## Record reads and locks

`query(...).fetchRecord()` executes the query and returns its single row.
`ignoreMissing=True` returns None for no row; otherwise missing or multiple
rows raise the corresponding record error. It applies the query filters like
every other terminal. For a primary-key read with lazy relations, see
[record Bags](queries.md#lazy-record-bags).

`for_update=True` acquires locks only at execution. PostgreSQL uses
`FOR UPDATE OF t0`. SQLite uses `BEGIN IMMEDIATE` when no transaction is active;
in an existing transaction the driver issues a zero-row self-update on the
physical table to acquire the write reservation. Neither path commits,
opens a second connection or changes a row as part of lock acquisition.

## One model construction

`AsqueelDb(source)` is the only way to obtain the model: the database exists
first, then `recipe.render(target=db)` builds the hierarchical `DbModel` into it
with the generic walk/finalize construction. `recipe.render()` without a
database target raises `TypeError`.

The SELECT and write compilers and physical migration projection consume that
same hierarchy. There is no descriptor graph or alternative projection path.

## Native reads

`AsqueelDb(config)` uses `read_compiler="rust"`. PostgreSQL also applies
eligible SQL tree rewrites. SQLite, DuckDB, MySQL and SQL Server use Rust
translation without PostgreSQL rewrites. Choose `read_compiler="rust_raw"`
to disable rewrites on PostgreSQL. Both native modes require a platform
wheel or an explicit library path and report errors without retrying in
Python. For a source-only installation choose
`AsqueelDb(config, read_compiler="python")` explicitly. This setting does
not change writes or select a migration engine.

Use the optimizer only for validated models and queries. Rewrites assume
ordinary equality on compatible key types, deterministic collations and
deterministic expressions. Evaluate result parity and execution plans on
your own dataset before deployment. An unchanged decision executes the
original Rust SQL. Driver parameter binding stays with the adapter.

To build a native wheel from the source distribution,
build the Rust bindings with `cargo build --manifest-path native/bindings/Cargo.toml --release --locked --lib`.
Set `ASQUEEL_BUILD_LIBRARY` to the absolute path of the resulting
`libasqueel_raw.dylib` (macOS) or `libasqueel_raw.so` (Linux) when running
`python -m hatchling build -t wheel`. Without that build setting the wheel
is pure Python. An explicit `ASQUEEL_RAW_LIBRARY` overrides the packaged
library at runtime.

Build the syntax inspector with `cargo build --manifest-path native/inspect/Cargo.toml --release --locked`
and point `ASQUEEL_BUILD_INSPECTOR` at the resulting executable when building
a native wheel. At runtime, `asqueel.grammar.inspect_clause` and
`asqueel.grammar.inspect_query` use the bundled inspector or an executable
on PATH. Set `ASQUEEL_INSPECT` for an explicit override. Install `asqueel[inspection]`
for a version of genro-bag supporting native TYTXL. The inspector does not
execute Python or SQL.
