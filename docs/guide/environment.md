# Work with a current environment

An environment is a scoped mapping of application context: current organization,
request language or a value used by several query predicates. Each
`ContextDb` owns its environment. Its compiler and its channels read it.
`connectionName` selects a channel, which opens at its first use. Other
context changes do not select a different database. Store selection and tenant routing
are separate application/database concerns.

## Set context for an operation

With the [tutorial](tutorial.md) database:

```python
query = db.table("sales.customer").query(
    columns="$id, $name", where="$id=:env_customer_id",
)
with db.tempEnv(customer_id=1):
    rows = query.fetch()
    assert rows[0]["name"] == "Ada"
    db.rollback()  # Finish this read-only transaction.
```

The parameter `:env_customer_id` uses the environment key `customer_id`. The query
was constructed before entering the scope, but compiles inside it at `.fetch()`.
`currentEnv` exposes the live mutable mapping; `db.environment_snapshot()`
returns a detached copy.

For defaults, supply a mapping when you build the `AsqueelDb`. Each new
`ContextDb` starts from these defaults. This example is a separate script:

```python
from asqueel import AsqueelDb

# Shop is the application recipe from the tutorial.
db = AsqueelDb(Shop, environment={"language": "en"})
with db.open() as mydb:
    assert mydb.currentEnv["language"] == "en"
    with mydb.tempEnv(language="it", organization=10):
        assert mydb.currentEnv["language"] == "it"
        with mydb.tempEnv(organization=20):
            assert mydb.currentEnv["organization"] == 20
        assert mydb.currentEnv["organization"] == 10
    assert mydb.currentEnv["language"] == "en"
    assert "organization" not in mydb.currentEnv
db.close()
```

Application scopes follow legacy `tempEnv`: keys that existed on entry are
restored on exit, including on exception. A newly introduced key is removed if
its value is still equal to the supplied temporary value; if replaced with a
different value, it remains. Changes to unrelated keys remain as well. Temporary
values are not deep-copied. These details matter for mutable context and pending
application state.

`None` is a value, not removal of a key; for a partition, `current_<path>=None`
filters nothing, like absence. Use `del db.currentEnv['key']`
or `.pop()` to remove a key. `db.updateEnv(...)` updates values; with
`_excludeNoneValues=True` it skips only None, preserving 0 and False.
`db.currentEnv = mapping` replaces the live dictionary, retaining its identity;
`db.clearCurrentEnv()` replaces it with an empty dictionary. Neither operation
commits or closes named connections.

`db.workdate` defaults to today's local date, evaluated when read. `db.locale`
uses a truthy explicit value, otherwise `GNR_LOCALE` when that variable exists,
otherwise Python's `locale.getlocale()[0]`. An empty default becomes `en_GB`;
in particular, `GNR_LOCALE=""` selects `en_GB`, not the system locale.
Both properties can be set explicitly. A false-valued override (`None`, `""`,
`False` or `0`) selects the fallback. Values are not coerced or validated:
there is no locale catalogue or Babel dependency. Unlike legacy's default-locale
validation, an unknown nonempty identifier is preserved. These properties do
not change the process locale, database collation or date formatting. Application
compiler snapshots resolve these defaults for `:env_workdate` and `:env_locale`.
Localization services belong to the application-linked layer; business-date
and locale context are available to queries without requiring a web page.

Defaults do not populate `currentEnv`. `tempEnv` restores overridden values,
also after exceptions, with the scope rules above. Each `ContextDb` owns its
values. Each execution reads the `:env_*` values again, `:env_workdate` and
`:env_locale` included (see the compilation rules below). A value that changed
after the compilation does not raise an error. Explicit query parameters take
precedence over environment values.

## Bind explicit values or fall back to context

Explicit parameters take precedence over environment lookup:

```python
with db.tempEnv(minimum_total=100):
    query = db.table("sales.invoice").query(
        columns="$id, $total", where="$total >= :env_minimum_total",
    )
    assert query.compiled.params["env_minimum_total"] == 100
    explicit = db.table("sales.invoice").query(
        columns="$id, $total", where="$total >= :env_minimum_total",
        env_minimum_total=250,
    )
    assert explicit.compiled.params["env_minimum_total"] == 250
```

A normal `:minimum_total` parameter does not fall back to the environment; the
`env_` prefix activates that convention. Missing values are bound as `None` (SQL NULL). Context values are bound data, never SQL fragments. The same lookup
works in projections, formulas, ordering and write predicates.

Overriding a placeholder does not change the environment or bypass a separate
partition policy. Policies read their declared context keys independently.

## Live context and detached snapshots

Use `db.currentEnv` when deliberately changing application context, and
`db.environment_snapshot()` for a detached snapshot with a read-only outer
mapping. The snapshot also resolves the workdate/locale defaults for
compilation. Snapshot nested values are copied.

Custom values used in snapshots must support `deepcopy`. The mutable application
mapping and its temporary scopes belong to one `ContextDb`. Each `ContextDb`
gets its own mapping. Do not pass that mutable mapping to another `ContextDb`.

## Reuse a query in another environment

```python
query = db.table("sales.customer").query(
    columns="$id, $name", where="$id=:env_customer_id",
)
with db.tempEnv(customer_id=1):
    first = query.fetch()   # compiles once, reads customer_id=1
with db.tempEnv(customer_id=2):
    second = query.fetch()  # same SQL text, reads customer_id=2
db.rollback()
```

As in legacy, a query compiles once, on first use, and keeps its compiled form
(A2.19): `query.compiled`, `query.sqltext` and `query.sqlparams` always return the
same compilation. The `:env_*` parameters are not frozen in it: every execution
reads them again from the current environment, also for a saved `CompiledQuery`
passed to `db.execute`. What the environment changes in the SQL text itself
(partition guards, `#PERIOD` dates) stays the one of the first compilation:
build a new query in the new scope to change it.

Explicit parameter values (`env_customer_id=5` passed to the query) are caller
inputs: they are not read from the environment.

`ignore_partition=True` removes partition dependencies but does not remove any
other `:env_*` dependency. Direct psycopg execution does not perform Asqueel's
environment checks.

## Combine context scopes with one transaction

For `app.document` from the [row-policy guide](row-policies.md):

```python
try:
    with db.tempEnv(organization=10):
        db.table("app.document").insert({"id": 100, "title": "First organization"})
    with db.tempEnv(organization=20):
        db.table("app.document").insert({"id": 101, "title": "Second organization"})
    db.commit()
except Exception:
    db.rollback()
    raise

```

Both operations share one transaction. Their partition columns are filled using
their respective current organization. Switching context does not switch databases.
The model graph is shared. Mutable application environments and channels
belong to each `ContextDb`.

## Compile without a database

`QueryCompiler(model, adapter, environment={...})` compiles against a plain
mapping of defaults. Execution needs a `ContextDb`: its compiler reads the
`currentEnv` of that `ContextDb`.

## Application-owned request boundary

A host mixes in `AsqueelDbMixin` to give the `ContextDb` of each call. In a
page, a request or a routing class, `self.db` is that `ContextDb`:

```python
def save(self, name):
    db = self.db
    with db.tempEnv(organization=10):
        db.table("app.document").insert({"id": 102, "title": name})
    db.commit()
```

- The first read of `self.db` in a call opens the `ContextDb`, with a new
  `currentEnv` from the defaults. Later reads in the same call give the same
  object.
- Business code commits explicitly.
- At the end of the call the host ends the `ContextDb`. It rolls back the work
  that is not committed, with a warning. It does not undo a commit.
- A channel of `tempEnv(connectionName=...)` ends with the `ContextDb` that
  opened it.
- Code in the call cannot end the `ContextDb`: it has no `close()`, no
  `abort()` and no `with`.

A dispatcher that is not a host calls `db.open()` for each request and ends
the object with `close()` or `abort()`. See
[sessions](transactions.md#sessions).
`clearCurrentEnv()` alone does not roll back work; it drops the pending
deferred callbacks, which live in `currentEnv`.
