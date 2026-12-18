# Compile queries without executing them

Asqueel has one live model and one SELECT compiler, `QueryCompiler`. On
PostgreSQL the database uses its subclass `PostgresQueryCompiler`, which
changes only the SQL forms where PostgreSQL differs; see
[queries](queries.md#compose-reads). `AsqueelDb(source)` renders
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
`SUM / NULLIF(COUNT(*), 0)` threshold. Empty groups preserve zero counts
and null sums.

`share_grouped_top` reuses a group key selected by descending sum and then
ascending key with `LIMIT 1`. A relation can join on the selected key.
A dependent sum with the same source, joins and correlation can be projected
in the same group. Two rankings across joined tables can use separate
`DISTINCT ON` queries for a full read. These options do not add a new
relation syntax.

Both options accept simple comparisons such as
`$customer_id=#THIS.id AND $total>=:minimum`. The compiler compares the
physical correlation and ordered predicates before sharing a source.
Local scalar constants declared in subquery `sqlparams` can match by type
and value even when their generated names differ. Public and environment
parameters match by name. Two inputs `:a` and `:b` remain independent
when their defaults coincide, so a later `fetch(b=500)` is safe.
A dependent sum can share the ranking calculation when it uses the same
measure and restrictions. For a different measure, the compiler reuses the
winning key and evaluates the sum only for that group.

Either option enables the per-SELECT registry for repeated scalar expressions
and [existence tests](queries.md#reuse-an-existence-test-on-postgresql).
Turning both off retains the earlier sharing of basic correlated aggregates.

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

Relations toward one use the legacy join resolution and aliases. A to-many
relation operation is written `@relation.operation(...)`. Dispatch looks for
`many_operation` and raises `UnsupportedFeatureError` when it is absent. The handlers
`many_aggr` and `many_exists` share the relation correlation and virtual filters.
The latter emits a correlated `EXISTS` with a constant projection. Its optional
predicate resolves fields and parameters inside the child SELECT. See
[existence predicates](queries.md#filter-by-related-rows-with-exists) and
[aggregates](queries.md#aggregate-related-rows-with-aggr).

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
