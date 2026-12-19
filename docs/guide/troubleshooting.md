# Diagnose common problems

Start by identifying the stage that failed: configuration/rendering, compilation,
execution or transaction completion. Compilation does not contact PostgreSQL;
successful compilation does not prove that the physical schema or arbitrary SQL
expression is valid on the server.

## Inspect the query you intended to run

```python
query = db.table("sales.invoice").query(
    columns="$id, $total", where="$id=:wanted", wanted=10,
)
compiled = query.compiled
print(compiled.sql)
print(dict(compiled.params))
print([column.name for column in compiled.columns])
```

If the table has a partition policy, enter the required `db.tempEnv(...)` scope
before compiling. Parameters may contain private data; do not blindly publish
logs. Use the SQL and parameter mapping together when reproducing a statement;
do not interpolate the mapping into SQL yourself.

## Configuration and model errors

| Symptom | What to check |
|---|---|
| Unknown or ambiguous table | Use its fully qualified logical name; inspect `db.model.tables`. |
| Unknown column/relation | Use model names rather than physical names. A forward relation is named by its owning column: `@customer_id.name`. |
| Duplicate collection or declaration | Pass the table to each helper and declare fields directly on it. Check for duplicate names before resolving the model. |
| Invalid relation target | The target must exist in the complete model and have a recognized primary/unique key. `one_one` is not proof of uniqueness. |
| Layer does not override the expected value | Layers need the same root label and matching declaration paths. Read through `.config(...)`. |
| Missing config value | `None` means missing in the config read stack; use `default=` for optional reads. |
| Declaration fails to render | Check the effective grammar, reference targets and the renderer diagnostic. |

Building a database does not create tables. A server error such as “relation does
not exist” often means the model's physical schema/table has not been created,
or its physical-name mapping differs from the existing database.

## Unexpected rows or values

| Symptom | Explanation and next step |
|---|---|
| No rows despite a matching WHERE | Check partition context and draft/deletion filters; policies are combined with WHERE. |
| An allowed set returns nothing | `allowed=[]` intentionally matches no rows; current and allowed restrictions intersect. |
| Missing related values | Traversal is a LEFT JOIN; an absent target returns NULL. |
| A related filter removes a base row | A WHERE condition on a joined target must still be true; LEFT JOIN does not override it. |
| A formula total includes deleted/draft rows | Formula subqueries include these by default. Set `excludeDraft=True` / `excludeLogicalDeleted=True` in the definition. |
| Empty SUM is NULL | This is PostgreSQL aggregate behavior. Use an explicit `COALESCE` when zero is intended. |
| Scalar subquery returns multiple rows | Choose an aggregate or explicit ordered `limit=1`; no implicit limit is added. |
| Changes to a fetched row are not saved | Results are data. Pass writable fields to `table.update(...)`. |
| SELECT `*` becomes expensive or gains fields | It includes virtual columns; choose an explicit projection. |

## Transaction and lifecycle errors

| Symptom | Explanation and recovery |
|---|---|
| Writes disappear at the end of a request | The host rolls back the work that is not committed, with a warning. Call `self.db.commit()` before the end of the call. |
| `TransactionStateError` at `close()`: work not committed | `close()` on an object from `open()` refuses work that is not committed. Call `commit()` or `abort()` first. |
| Connection is rollback-only | A table/shared write hook failed or rollback failed. Roll back explicitly; ordinary SQL execution errors already trigger automatic rollback. |
| `UnusedQueryParameterWarning` | A query keyword is not used by the query (often a misspelled parameter name). The query still runs; the warning names the keyword and the parameters the query uses. |
| `RecordNotFoundError` | No visible record matched, or a hooked write failed to identify its row. Review the selector and scope. |
| `RecordMultipleRowsError` | A record read or hooked update/delete matched more than one row. Fix the selector; do not hide matches with a limit. |
| `TransactionStateError`: the shared AsqueelDb holds no connection | Statements run on a `ContextDb`. In a request use `self.db`. In a script use `mydb = db.open()`. |
| `TransactionStateError`: session closed | A `ContextDb` after `close()` or `abort()` refuses any use. Open a new one with `db.open()`. |
| `AttributeError` on `self.db.close()`, or `TypeError` on `with self.db:` | The host ends the `ContextDb` of a request. Only an object from `db.open()` has `close()`, `abort()` and the `with`. |
| `TransactionStateError`: already executing | Two threads used one `ContextDb` at the same time. Give each concurrent worker its own `db.open()`. |
| `TransactionStateError` on a `:memory:` database | A `:memory:` database lends its connection to one `ContextDb` at a time. End the open `ContextDb` first. |
| Warning `closed with uncommitted work, rolled back` | The host or `AsqueelDb.close()` ended a `ContextDb` with work not committed. Commit or roll back before the end of the call; see [sessions](transactions.md#close-with-uncommitted-work). |
| Commit raised a driver error | The server outcome was not confirmed. Reconcile using application identifiers before retrying. |

Driver exceptions such as `psycopg.errors.UniqueViolation` propagate unchanged.
Catch those you can handle **outside** the transaction block. A Python hook's
external side effects are not undone by a SQL rollback.

## Migration refuses a model

A migration projection rejects structures it cannot faithfully represent. Do not
remove metadata merely to get past validation.

Check [migrations](migrations.md) for projection limits and command preparation.

## Prepare a useful bug report

Include the installed Asqueel version, Python/PostgreSQL versions, a minimal
recipe, the API call and full exception, plus relevant generated SQL and sanitized
parameters. State whether the issue occurs without execution. Describe the
expected rows and the actual result, including NULL and empty-collection cases.
A small disposable schema is easier to reproduce than a complete application.
