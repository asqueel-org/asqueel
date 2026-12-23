# Cached fetch

A cached fetch materializes the rows of a query in the database under a name
`owner:name`. Pages of those rows are read later by start and count, sorted
and searched in the database, and dropped by owner. The Python process never
reads the rows to build it. It is available on PostgreSQL and SQLite; MySQL
and SQL Server raise `UnsupportedFeatureError` on every cached-fetch call.

## Enable it

The cached fetch is a db-level option:

```python
db.options().cachedFetch()
```

With it the model includes schema `_asql_` and its catalog table
`_asql_cached_fetch`, which `migrate()` creates. On SQLite the schema is the
attached file `_asql_.db`, like any other schema. Without the option every
cached-fetch call raises `UnsupportedFeatureError`. `cachedFetch()` at any
other level raises.

## Create a cached fetch

`fetch(destinationName='owner:name')` runs the query as
`CREATE TABLE ... AS SELECT` (an unlogged table on PostgreSQL) and returns the
number of rows:

```python
customers = db.table("sales.customer")
count = customers.query(
    columns="$id, $name, $city", where="$active IS TRUE", order_by="$name",
).fetch(destinationName="page42:customers")
```

- The name splits at the first `:`. An owner and a name are both required. An
  owner may not contain `,`, `(`, `)`, start with `!` nor start or end with a space.
- A fetch on an existing `owner:name` replaces it.
- `destination=` and `destinationName=` together raise; `format=` with
  `destinationName=` raises.
- The result lives in schema `_asql_` as table `p<owner>_<name>`. Characters
  other than letters, digits and `_` become `_`; beyond 63 bytes the name part
  becomes the first 12 hex characters of its SHA-256. Two names that give the
  same table raise.
- The work runs on the separate channel `'_asql_cached_fetch'` of the call,
  on the target of the caller's `ContextDb`, and is committed there. The
  caller's `ContextDb` is never committed. On SQLite `:memory:` the separate
  channel cannot open, and the fetch raises. The shared `AsqueelDb`, which has
  no `currentEnv` of a call, raises too.
- The separate channel sees only committed data: rows the caller wrote and
  has not committed yet are not in the result.
- A second fetch of the same `owner:name` from another process waits for the
  first and then replaces it.
- On SQLite the fetch holds the database's write lock until its commit: a long
  fetch makes the other writers wait, up to their busy timeout.

The destination belongs to `fetch()`. A cached fetch wraps the same prepared
SELECT used by a regular fetch in an outer SELECT that adds a zero-based
`_rowidx`. The original projection, grouping, distinctness, ordering, limits,
offset and bindings stay inside the wrapper. The first row of a limited
result starts at zero even when the query has an offset.

When the ordering uses simple projected names, numbering repeats those keys
and uses the projected primary key to break ties. Grouped and distinct reads
use the projected columns as tie breakers. For hidden keys or expressions
the wrapper numbers the incoming rows without evaluating the expression
again. For repeatable pages across separate materializations, project the
sort keys and specify a total order in the original query, especially when
using a limit or offset.

Use `query.fetch(destinationName="page42:customers", minimum=5)`
to change a scalar or collection binding for this materialization alone.

## Query a snapshot as a read-only table

After upgrading, run `migrate()` once to add the nullable `projection`
column to the shared catalog. A new fetch saves a versioned description
of its columns in the same transaction as the result. Existing snapshots
remain readable. Recreate them to enable relation navigation.

The following example assumes that `sales.invoice.customer_id` references
`sales.customer.id`. Project the key and any values that should be frozen.

```python
invoices = db.table("sales.invoice")
invoices.query(
    columns="$id, $customer_id AS client, @customer_id.state AS state, $amount, $label"
).fetch(destinationName="page42:invoices")

cached = invoices.cached("page42:invoices")
cached.search("paid")
groups = cached.query(
    columns="$state, COUNT(*) AS n, SUM($amount) AS total",
    where="$amount >= :minimum",
    group_by="$state",
    having="SUM($amount) >= :threshold",
    order_by="total DESC, $state",
    limit=50, offset=0,
    sqlparams=dict(minimum=10, threshold=100),
)
number_of_groups = groups.count()
page = groups.fetch(row_factory=dict)
```

Search restricts the source rows. `where` filters that selection before
grouping. `having` filters the groups. The outer `count()` ignores the
page size and offset. A persisted sort orders detail pages only. Give
the groups a stable order of their own.

To read the detail behind a group, reuse the search and row predicate.
A group whose key is null requires `IS NULL`.

```python
def detail(state):
    predicate = "$state IS NULL" if state is None else "$state = :state"
    params = {} if state is None else dict(state=state)
    return cached.query(
        "$id, $amount, $state, @client.state AS current_state",
        where=f"$amount >= :minimum AND {predicate}",
        minimum=10, sqlparams=params, order_by="$id",
    ).fetch(row_factory=dict)
```

`$state` reads the saved value. `@client.state` joins the current customer
through the saved key. Use saved values for consistent totals and details.
The usual projected-relation rules apply. Keep all components of a composite
key and the columns needed by the join predicate. A computed value named
like a key does not establish a relation.

`cached.metadata` returns ordered dictionaries with `name`, `dtype`, `source`,
`origin`, `ui`, `kind` and `relation`. The kind distinguishes columns,
expressions, common aggregates and technical fields. A navigable forward
relation records the target table, target key, exposed local fields and
an internal signature. Types or origins can be unknown. The catalog holds
no executable join text. Asqueel resolves joins against the current model.

## Read pages

```python
cached = customers.cached("page42:customers")
first = cached.query("$id, $name", start=0, count=30).fetch()
lyon = cached.query(where="$city = :city", city="Lyon", order_by="$name", limit=30).fetch()
```

- `start` and `count` remain aliases for `offset` and `limit`. Use one
  spelling for each. Offsets start at zero and page sizes must be positive.
- Bare SQL column names remain available. Prefer `$name` for model metadata.
  A star includes `_rowidx` and hides the auxiliary `_sortidx`.
- Simple pages use the numbering index. Call `.query()` on a cached query
  to compose a further SELECT over its result.
- Reopen the selection after replacement or a change to the active search
  or sort in another session. Writes and row locking are unsupported.

## Sort

`sort()` orders the pages without touching the result table:

```python
cached.sort("city desc, name")
cached.sort(None)  # back to the original order
```

The sort table `s<owner>_<name>` holds `(_sortidx, _rowidx)`, with ties
ordered by `_rowidx`. A new sort replaces it; `sort(None)` drops it. A sort
keeps the active search.

## Search

`search(seed)` keeps only the rows whose text columns hold every token of the
seed, and returns the new total:

```python
total = cached.search("lyon mart")
total = cached.search(None)  # every row again
```

- The text columns are joined by a space; the seed is split on whitespace and
  every token must match.
- The match is case-insensitive (`ILIKE` on PostgreSQL, `LIKE` on SQLite);
  `%` and `_` in the seed are literal.
- The matching rows are renumbered from 0 and keep the active sort.
- `search(None)` clears the filter and returns the unfiltered total.

## Clean up

`cleanup_cached_tables(owner=...)` drops result tables, sort tables and catalog
rows together:

```python
db.cleanup_cached_tables(owner="page42")
db.cleanup_cached_tables(owner="page42,page43")
db.cleanup_cached_tables(owner="!(page42,page43)")  # every owner except these
```

A missing or empty owner, `'!()'`, and `!` or parentheses outside the
`!(...)` form raise. The cleanup runs on the separate channel and is
committed there.
