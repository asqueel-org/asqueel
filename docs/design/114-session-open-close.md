# 114 — Sessions, the database of a call, and open/close

2 December 2026. Discussion document. It starts from a user report, it
explains how asqueel reached 0.10.0, and it ends with a proposal. The
proposal is not implemented. It brings one more partial breaking change.

## 1. Starting point: the Sealot report

Christopher (Sealot) upgraded from asqueel 0.9.5 to 0.10.0. The server
failed at the first login. Sealot used `with db.session() as s:` in 17
places, and in 0.10.0 `SessionDb` is no longer a context manager.

Sealot now uses its own helper, `opened(db)`: it calls `db.session()`,
yields the result, and calls `close()` in `finally`. All 292 Sealot tests
pass with it.

The report asks four questions:

1. Was the removal of `__enter__` and `__exit__` intended?
2. What is the recommended form outside a host call (CLI, scheduled task,
   script)?
3. How does code inside a request get a separate transaction, for example a
   log that must stay when the request rolls back?
4. kajenn-db 0.1.1 accepts only asqueel earlier than 0.10.

The report also finds a real risk. Inside a request, `db.session()` returns
the session that the host opened for the request. A block that closes it
closes the session of the host. If the block does not commit, the close
rolls back the work of the request too.

Two facts correct the report:

- The removal has an entry. The 0.10.0 section of `CHANGELOG.md` starts with
  "Breaking: `SessionDb` no longer supports `with` (#86)", and the GitHub
  Release carries it. The README is not the only trace.
- The kajenn-db fix exists on `develop` (`asqueel>=0.10,<0.11`). It is not
  released yet.

## 2. The habits we want to keep

The legacy GenroPy model has these properties. Application code depends on
them, and the team wants to keep them.

- **`page.db` is the database.** It is a property. The first read clears the
  environment of the call and applies the values of the page. Later reads
  return the same object.
- **Application code does not open or close.** At the end of the request the
  site calls `closeConnection()`. It rolls back what is not committed and
  closes the connections.
- **The commit is explicit.** Work without a commit is lost, and it is lost
  early and visibly. An automatic commit at the end of a block can save data
  that was wrong. A lost record is a smaller damage than a saved wrong record.
- **Named connections are independent channels.** `tempEnv(connectionName=
  'log')` sends the statements to a second connection with its own
  transaction. A commit on one channel does not touch the others.

The same syntax runs in every page:

```python
self.db.table('sales.customer').insert({...})
self.db.commit()
```

## 3. Why the model had to change

The legacy state of a call lives inside the shared database object, in a
dictionary per thread. In WSGI one call runs on one thread, so the thread
identifies the call.

In ASGI a call is a task. Its synchronous work runs on threads that a pool
lends for a short time. The thread no longer identifies the call:

- one call can run on two threads and see two different states;
- one thread can serve two calls and mix their states.

So the state had to follow the call, not the thread.

## 4. The steps, and the reason for each

### 4.1 A block for work outside a request

Scripts, schedulers and tests have no page and no site cleanup. A function
`session(db, **env)` was added as a `with` block. Entry did what the first
read of `page.db` does: clear the environment and apply the values. Exit did
what the site cleanup does: `closeConnection()`. The block copied the life of
a legacy request for code without a request.

### 4.2 One object for each call

The state of a call moved out of the shared database into an object for each
call. The design discussion produced these requirements:

- The application still writes `db`. In legacy `db` is "a name and a
  meaning", and the new object must keep that name.
- The object behaves as the database: `table()`, `query()`, `commit()`.
- The object carries what is temporary: the connection, `currentEnv`, the
  transaction state, the commit queues.

The object became a subclass of `AsqueelDb`, called `SessionDb`. It shares
the model and the configuration of the shared database by reference.
Inheritance was preferred to delegation for three reasons:

- `isinstance(x, AsqueelDb)` is true, so code and type hints that check the
  type keep working;
- inherited methods run with `self` equal to the object of the call, not to
  the shared database that has no connection;
- tracebacks and type checkers show the real methods.

The host gives this object as `self.db`, `request.db` or `page.db`.

### 4.3 The `with` moved onto the object

In the same step the `with` moved from the script function to the object of
the call: `with db.session() as s:`. The documentation then showed it as the
main form, also for code inside a request.

This was a change that nobody asked for. It had two consequences:

- Application code opened and closed an object that the host owns. In legacy
  the host does this, never the page.
- Code inside a request could close the session of the request, as Sealot
  later found.

### 4.4 0.10.0 removed the `with`

`SessionDb` lost `__enter__` and `__exit__`. The documented forms became:

- in a request: `self.db`, given and closed by the host;
- in a script: `db = shared.session()`, then `db.close()` in `finally`.

The removal also covered scripts, as a consequence of the general rule. The
script case was not discussed on its own. The Sealot question 2 is exactly
this gap.

### 4.5 Why the design oscillated

Each step tried to satisfy two goals at the same time:

- **Keep the habits:** `db` is the database, the host owns the lifecycle, the
  commit is explicit, named connections stay channels.
- **Be more precise:** one object for each call, a clear owner for each
  object.

A step that served one goal often weakened the other. The `with` made the
lifecycle precise, but it moved the lifecycle away from the host. Its removal
restored the host, but it left scripts without a block form.

## 5. Terms, and where they collide

Part of the confusion comes from names that mean different things in
different places.

| Term | Meaning in asqueel | Other meanings |
|---|---|---|
| session | the unit of work of one call, from open to close | PostgreSQL: the life of one connection. The guide must say "an asqueel session is not a PostgreSQL session". |
| `SessionDb` | the database object of one call | The name reads as a kind of database, not as an object that lives for one call. |
| `session()` | returns the `SessionDb` of the current call, and reuses an open one | The name says "session" but the result is a database object. The reuse is not visible in the name. |
| connection | the physical connection that a `SessionDb` holds | Legacy and PostgreSQL: an independent channel. Also the recipe element `connection(...)`, the legacy property `db.connection`, and the legacy `page.connection` (the browser connection). |
| named connection | today a named `SessionDb` of the call: `db.session('log')` or `tempEnv(connectionName='log')` | Legacy: a second physical connection chosen through the environment. |

Some names were examined for the class of the object of the call:

- `DbProxy`: correct in the general sense ("acts for the database in this
  call"). In Python a proxy forwards calls to another object. PgBouncer is a
  proxy of PostgreSQL connections.
- `TransactionDb`: rejected. One object holds many transactions in sequence.
  After `commit()` the object continues.
- `ContextDb`: close to the definition "a database with the context of a
  call". It does not collide with the PostgreSQL session. "Context" also
  recalls Python context managers.

## 6. Proposal

Inside and outside a request the code uses the same kind of object, with
the same database methods. Only the owner of its lifecycle changes: the
host, or the code that calls `open()`.

### 6.1 Definitions

- A **session** is the unit of work of one call, from start to end. It is a
  span of time, not an object.
- A **`ContextDb`** is the database of one call: the shared model plus the
  context of that call (connection, `currentEnv`, transaction state, commit
  queues). It lives as long as the session. The class replaces `SessionDb`.
- The **host** gives a `ContextDb` to a page or a request, and ends it.
- **`open()`** gives a new `ContextDb` to code that has no host. That code
  ends it with **`close()`** or **`abort()`**.

### 6.2 In a page, a request or a routing class

```python
db = self.db                   # the ContextDb of the call, given by the host
db.table('sales.customer').insert({...})
db.commit()
```

`self.db` is the `ContextDb` of the call. Every read in the same call gives
the same `ContextDb`. It is held in a `ContextVar`, because a `ContextVar`
follows the call and not the thread or the page:

- the first read finds the `ContextVar` empty, opens a `ContextDb` and puts
  it there;
- later reads in the same call get the same `ContextDb` from it;
- at the end of the call the host ends it, with a rollback of the work that
  is not committed, and the `ContextVar` is empty again.

This works in WSGI, in ASGI and in a single-page application, where one page
makes many calls. Code that does not receive `db` as an argument, such as
table hooks, finds the current `ContextDb` in the same `ContextVar`.

A routing class uses the same rule:

```python
class Customers(RoutingClass):
    @route()
    def save(self, name):
        self.db.table('sales.customer').insert({'name': name})
        self.db.commit()
```

The instance of a routing class lives long and serves many calls. `self.db`
is not stored on the instance: it reads the `ContextVar` of the current call.
Two parallel calls on the same instance get two different `ContextDb`
objects.

The object that the host gives has no `close()`, no `abort()` and no `with`.
`self.db.close()` raises `AttributeError`, and `with self.db:` raises
`TypeError`. Code in a page or a request cannot end the session of the call.

### 6.3 Other databases in the same call

```python
self.db                  # the default database: the legacy habit
self.get_db()            # the same object as self.db
self.get_db('foo')       # the ContextDb of another database
```

Most calls use only the default database. So `self.db` stays a property,
and one method gives every database by name. `get_db()` without a name gives
the default database, and the same rule finds it for `self.db` and for
`get_db()`. In a page both names give a `ContextDb`, so "db" has one meaning
there. The host ends these objects too, at the end of the call.

Forms examined and not kept:

- `self.db['foo']`: `self.db` becomes a database and a collection of
  databases at the same time. In Genro objects `[]` is a path.
- `self.dbs['foo']`: a second name for one need.
- `self.db('foo')`: it breaks the legacy property `page.db`, and the default
  case pays `()` for the rare case.
- `alternate_db`, `sec_db`: in database terms "alternate" and "secondary"
  mean a replica or a failover, not a different database used at the same
  time.

### 6.4 Channels and stores, as in legacy

`tempEnv` is the only selector of a channel (`connectionName`) and of a
physical store (`storename`). Application code never gets a second object.

```python
with self.db.tempEnv(connectionName='log'):
    self.db.table('sys.audit').insert({...})
    self.db.commit()            # commits the 'log' channel only
self.db.rollback()              # the audit row stays
```

- Inside the block, statements, `commit()` and `rollback()` go to the
  channel. Hooks and code that does not receive `db` follow the same channel.
- The channel opens at its first use. It ends with the `ContextDb` that
  opened it: at the end of the call, or at `close()` or `abort()`.
- `tempEnv(storename=...)` keeps the legacy syntax. Stores are not in the
  first release, so today it raises an error.

### 6.5 Outside a request

```python
db = AsqueelDb(Recipe)               # one for each process

mydb = db.open(user='scheduler')     # explicit form
try:
    mydb.table('app.document').insert({...})
    mydb.commit()
except BaseException:
    mydb.abort()
    raise
mydb.close()

with db.open(user='scheduler') as mydb:  # block form, same effect
    mydb.table('app.document').insert({...})
    mydb.commit()
```

- The variable names what the instance is. An `AsqueelDb` is `db`.
- `open()` always gives a new object. It never gives the object of the host.
  The word "connection" is implied.
- Only the object that `open()` gives has `close()`, `abort()` and the
  `with`. A mixin adds them to the class of the call.
- `close()` ends the object. When work is not committed, it raises an error
  and changes nothing. The code must call `commit()` or `abort()` first.
- `abort()` rolls back the work that is not committed and ends the object.
- After `close()` or `abort()`, any use of the object raises an error.
- The `with` works as with the Python built-in `open()`. A normal exit calls
  `close()`. An exit through an exception calls `abort()`, and the exception
  continues.
- `closeConnection()` is not for application code.

### 6.6 Effect on the Sealot questions

1. The removal was intended. The proposal restores a block form, on a
   different entry point: `open()`.
2. Outside a host call: `with db.open(...) as mydb:` or the explicit form. No
   application needs its own helper.
3. A separate transaction inside a request: a `tempEnv(connectionName=...)`
   block, as in legacy (6.4).
4. kajenn-db: a release that accepts the new asqueel is necessary in any
   case.

### 6.7 Breaking change

- `SessionDb` becomes `ContextDb`.
- Scripts that use `session()` move to `open()`. The host does not need
  `session()` to give `self.db`: the `ContextVar` does it.
- `close()` raises an error when work is not committed. `abort()` is the
  close with a rollback.
- `db.session('log')` disappears. Code that uses it moves to
  `tempEnv(connectionName='log')`.

## 7. Gap between asqueel 0.10 and the proposal

**asqueel 0.10:**

- The class is still `SessionDb`.
- `open()` does not exist. Code opens with `session()`, which returns the
  current object of the call when there is one.
- `self.db` of `AsqueelDbMixin` already behaves as the proposal says: the same
  object for the whole call, held in the `ContextVar`, closed at the end of
  the call. It gets the object through `session()`.
- There is no `with`.
- `get_db(name)` needs the name. Without a name it fails.
- `self.db` and `get_db('default')` follow different rules. When the
  application has no `default` database, `self.db` uses the database of the
  server, and `get_db('default')` raises `KeyError`.

**kajenn-db:**

- A routing class does not use `self.db`. It calls a method on the request:
  `_request.db()`, or `_request.async_db()` in an async route.
- The close at the end of the request already exists: the handler does it.

**gramlot-py-server:**

- It calls `session()` and `close()` directly.

**Summary:** the close at the end of the request is already in place. These
changes remain:

- the name `ContextDb`;
- `open()` in place of `session()`;
- `close()` and `abort()` only on the object of `open()`, through a mixin;
- `get_db()` with an optional name, and one rule for `self.db` and
  `get_db()`;
- the removal of `db.session(name)` from the application API. The channel
  routing of `tempEnv(connectionName=...)` already exists;
- in kajenn-db, `self.db` in place of `_request.db()`.

## 8. Open points

None.
