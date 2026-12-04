# Transactions and database access

An `AsqueelDb` holds the model and the configuration shared by every call.
A `ContextDb` is the database of one call: it holds the connection,
`currentEnv`, transaction state and commit queues of that call
([sessions](#sessions)). In a request the host gives it as `self.db`. A script
gets it from `db.open()`. Table operations and direct SQL run on a
`ContextDb`, through one execution path. The connection opens at the first
statement. Statements stay pending until `commit()` or `rollback()`. Commit
keeps the connection for reuse. There is no public transaction object.
In the examples below `db` is a `ContextDb`, for example `db = self.db`.

## Complete work explicitly

```python
customer = db.table('sales.customer')
try:
    customer.insert({'id': 1, 'name': 'Ada'})
    customer.insert({'id': 2, 'name': 'Grace'})
    db.commit()
except Exception:
    db.rollback()
    raise
```

Hooks and nested table writes participate in the same selected connection.
Reads also open a transaction. `execute()` commits only with `autocommit=True`.
Every `db.commit()` ends by calling `db.onDbCommitted()`, a method without
effect that a database subclass overrides, also when nothing was pending.

## Select context with tempEnv

```python
with db.tempEnv(connectionName='independent', user='scheduler'):
    db.table('sales.customer').insert({'id': 3, 'name': 'Independent'})
    db.commit()
```

`tempEnv` changes context, not transaction boundaries. Leaving it restores the
previous selection without committing, rolling back or closing a connection.
Nested `tempEnv` blocks are supported; they do not create savepoints.
With explicit named connection declarations, the selected name must be declared
in the [configuration](cli.md#connection-declaration). Older single-target
recipes allow additional runtime names using the same physical settings.

`tempEnv(connectionName='x')` is the only way to select a channel. A channel
is a named connection of the call, with its own deferred-callback queues and
error state. The main connection of a call is named `_main_connection`.

- Inside the block, statements, `commit()` and `rollback()` go to the channel
  `x`. Hooks and code that does not receive `db` follow the same channel.
- The channel opens at its first use, on the configured connection `x`
  (`main` when none is declared).
- The channel ends with the `ContextDb` that opened it: at the end of the
  call, or at `close()` or `abort()`.
- The environment of the block stays the one of the `ContextDb`.

A change of channel does not complete pending work. Each channel needs its own
commit or rollback. Independent connections cannot read each other's rows that
are not committed, and can block on each other's locks. On SQLite, finish the
current transaction before you start work on another channel to the same
files; see [SQLite](sqlite.md). `tempEnv(storename=...)` keeps its syntax, but
stores are not in this release: it raises an error.

## Errors and recovery

An SQL execution error automatically rolls back the selected connection before
propagating the original exception. A later operation can start new work.
A Python failure in a table hook or shared write hook marks the connection
rollback-only: explicitly roll it back before reuse. Catching that exception does
not make the incomplete write committable.

If a hook on A calls SQL on B and B's error escapes, B rolls back and A's
incomplete write becomes rollback-only. Other connections remain independent.
If rollback itself fails, the physical connection is discarded; the original
SQL exception is preserved and the connection stays rollback-only until
`db.rollback()`.

## Deferred work

- `db.deferToCommit(callback, *args, **kwargs)` runs before the SQL commit.
- `db.deferAfterCommit(callback, *args, **kwargs)` runs after a successful commit.
- `db.deferredRaise(exception)` prevents the next commit from succeeding.

Callbacks belong to the selected connection name. The queues live in
`db.currentEnv`, under `to_commit_defer_calls__main_db_<connectionName>` and
`after_commit_defer_calls__main_db_<connectionName>`; `clearCurrentEnv()` drops
them. `deferredRaise` appends to
`_pendingExceptions__main_db_<connectionName>`: legacy keeps one global
`currentEnv['_pendingExceptions']`, asqueel keeps one list per named
connection, like the deferred queues. The next commit of that name raises them
and empties the list; a rollback of that name empties it. `_deferredBlock` groups callbacks;
`_deferredId` controls deduplication within that grouping. Callbacks run with
`onCommittingStep=True` and their connection selected. They can execute SQL,
including through table methods, but cannot recursively commit, roll back or
close the executing connection.

```python
with db.tempEnv(connectionName='worker'):
    db.table('sales.customer').insert({'id': 4, 'name': 'New customer'})
    db.deferToCommit(validate_pending_changes)
    db.deferAfterCommit(publish_committed_change)
    db.commit()
```

The callback names above stand for application functions. A precommit failure
blocks completion until rollback. A postcommit failure cannot undo a commit
already accepted by the server. If that callback started more SQL work, it may
leave a new failed transaction requiring rollback. Automatic retry is not provided.

A commit whose driver call fails is uncertain: the server may have accepted
it. The connection is discarded and the error propagates. An uncertain commit
requires application reconciliation, not blind replay.

## Sessions

A session is the unit of work of one call, from start to end. A call is one
request, one job or one console command. A session is a span of time, not an
object. The `ContextDb` is the object that lives as long as the session. An
asqueel session is not a PostgreSQL session: the statements of the call reach
the server on the connection that the `ContextDb` opens.

### In a request

In a page, a request or a routing class, the host gives the `ContextDb` of the
call:

```python
db = self.db
db.table('sales.customer').insert({'id': 5, 'name': 'Request'})
db.commit()
```

- Every read of `self.db` in the same call gives the same `ContextDb`.
- `self.get_db()` gives the same object as `self.db`.
- `self.get_db('foo')` gives the `ContextDb` of the database `foo`.
- At the end of the call the host ends these objects. It rolls back the work
  that is not committed and logs a warning.
- These objects have no `close()`, no `abort()` and no `with`. `self.db.close()`
  raises `AttributeError`, and `with self.db:` raises `TypeError`.

See [application-owned request boundary](environment.md#application-owned-request-boundary)
and [configuration grammars](configuration-grammars.md).

### Outside a request

`db.open(*, target='main', **env)` on an `AsqueelDb` gives a new `ContextDb`.
The code that calls `open()` ends it.

```python
from asqueel import AsqueelDb

db = AsqueelDb('myapp')               # one for each process

mydb = db.open(user='scheduler')      # explicit form
try:
    mydb.table('sales.customer').insert({'id': 5, 'name': 'Batch'})
    mydb.commit()
except BaseException:
    mydb.abort()
    raise
mydb.close()

with db.open(user='scheduler') as mydb:   # block form, same effect
    mydb.table('sales.customer').insert({'id': 6, 'name': 'Batch'})
    mydb.commit()

db.close()
```

- `open()` always gives a new object. It never gives the object of a host.
- A new `ContextDb` copies the `environment=` defaults of the `AsqueelDb`, then
  applies `env`.
- `target` is the configured connection that the `ContextDb` connects to.
- `close()` ends the object. When work is not committed, it raises
  `TransactionStateError` and changes nothing. Call `commit()` or `abort()`
  first.
- `abort()` rolls back the work that is not committed and ends the object.
- After `close()` or `abort()`, any use of the object raises
  `TransactionStateError`.
- The `with` works as with the Python built-in `open()`. A normal exit calls
  `close()`. An exit through an exception calls `abort()`, and the exception
  continues.
- `AsqueelDb.close()` ends every open `ContextDb` of that database, with a
  rollback and a warning. It is the shutdown of the process.
- The shared `AsqueelDb` holds no connection: `execute`, `commit`,
  `rollback` and table writes on it raise `TransactionStateError`. It still
  compiles queries and reads the model.

### Close with uncommitted work

Work is not committed when the `ContextDb` or one of its channels ran a
statement other than a read, or has deferred callbacks in a queue. A read is
`SELECT`, `SHOW`, `EXPLAIN`, `VALUES`, a `WITH` without `INSERT`, `UPDATE`,
`DELETE` or `MERGE`, or a `PRAGMA` without `=`. `close()` on an object from
`open()` refuses this work with `TransactionStateError`. The end of the call
by the host and `AsqueelDb.close()` roll it back and log a warning on the
`asqueel.application` logger:

```text
database <model>, session <name>: closed with uncommitted work, rolled back
```

A `ContextDb` that only read ends without the warning. A test suite changes
the warning into a failure with a logger filter:

```python
import logging


class FailOnUncommittedClose(logging.Filter):
    def filter(self, record):
        if 'closed with uncommitted work' in record.getMessage():
            raise AssertionError(record.getMessage())
        return True


logging.getLogger('asqueel.application').addFilter(FailOnUncommittedClose())
```

### Calls, threads and tasks

The model and the table classes are shared. Each `ContextDb` has its own
tables, adapter, compilers, environment, connections and trigger stack. The
`ContextDb` of a call in a host lives in a `ContextVar` of the `AsqueelDb`.
Each `contextvars` context is a separate call. A new call on a reused worker
thread is also a separate call, after the host ended the previous one. A
`ContextDb` can move between threads of its call. Concurrent use of one
`ContextDb` (a statement, a fetch, a close) raises `TransactionStateError`.

Each asyncio task needs a `ContextDb` of its own. Two tasks that share one
`ContextDb` interleave their statements in one transaction between their
`await`s. Give each worker its own `db.open()`.

A `ContextDb` of an `AsqueelDb` subclass is an instance of a class derived
from `ContextDb` and from the subclass. It has the methods of the subclass,
but the `__init__` of the subclass does not run for it. Keep instance state on
the shared database and reach it as `mydb.shared`.

```python
def worker(db, user):
    with db.open(user=user) as mydb:
        rows = mydb.table('sales.customer').query().fetch()
        mydb.commit()
    return rows
```

### pgbouncer

pgbouncer is supported in `session` pool mode: a `ContextDb` keeps one server
connection from its first statement to its end. `transaction` pool mode is
not supported: it can hand each transaction a different server connection,
while two things asqueel uses live on one server connection. psycopg 3
prepares a statement on the server after it runs `prepare_threshold = 5`
times, and `cursorname` opens a server-side cursor.

### SQLite `:memory:`

One `ContextDb` at a time reaches a `:memory:` database. A second `open()`
while one `ContextDb` is open raises `TransactionStateError`. The `AsqueelDb`
opens one connection and lends it to the open `ContextDb`. The end of a
`ContextDb` and `migrate()` keep the data. `AsqueelDb.close()` discards it.
Work that a `ContextDb` did not commit is rolled back when the connection is
lent again.

An `AsqueelDb` whose recipe declares no package executes statements with the
same explicit completion rules. There is no second transaction API. See [direct execution](low-level-runtime.md)
and [write hooks](hooks.md).

### Recovery after a callback exception

A callback is removed before invocation; `commit()` does not automatically retry
it. A precommit exception blocks commit until rollback, which clears the pending
queues. An escaping postcommit Python exception stops dispatch; callbacks not yet
reached remain pending. If the
callback started new SQL work, roll back that failed work before reuse; this
cannot undo the earlier successful commit. Without new SQL, another `commit()`
is a no-op. If the application deliberately starts and commits new work in
the same context, it can run the remaining callbacks. Rollback or connection
cleanup clears them; SQL execution errors retain their automatic rollback rules.

At a request boundary, the host ends the `ContextDb` before the next request. Do not retry an entire
write just because an after-commit notification failed: the write is already
committed. External callback effects are not undone by database rollback.

The callback implementer can catch an expected external-service failure with
`try/except` and return normally to let later callbacks run. This does not
repair a database error: caught SQL or table-write failures retain the existing
rollback protections. Do not commit or roll back recursively inside a callback.
