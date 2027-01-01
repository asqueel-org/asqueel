# Changelog

All notable changes to asqueel are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.13.2] — 2027-01-01

- Fix [symbolic parameter handling](https://github.com/asqueel-org/asqueel-rs/issues/28).
  A previous text binding could make a later column or relation comparison return the wrong rows.
  Ordinary scalar parameters still reuse compiled plans.

## [0.13.1] — 2027-01-01

- Reuse eligible compiled read plans on the same model with fresh scalar bindings.
  Counts and reads use separate keys. Every fetch still queries the database.
- Reuse PostgreSQL optimizer rewrites for identical SQL without constant slots.

## [0.13.0] — 2026-12-31

### Query and model

- Declare recursive paths with `recursiveRelation` and filter related rows before aggregation.
- Use `rollup`, `cube` and `grouping_sets` when constructing a query or chaining calls. The bundled Rust compiler also handles window expressions, text slices, formatting and regular expressions according to backend capabilities.
- Inspect a query with `describe("en")` and check for rows on the selected page with `exists()`. As before, `limit=0` means no limit.
- Use `computedColumn` for application-side values. Declare dependencies with `depends_on` and supply the method on the application table. These values are computed after the database returns the rows.

### Upgrading from 0.12.1

- Replace `pyColumn` declarations with `computedColumn` and review their dependencies and callbacks.
- Remove obsolete declarations of `reset`, `df`, `fullUpd`, `sysrecords`, `release`, `retention`, `broadcast`, `archive` and `enabled_when`. Regenerate serialized configurations containing `option_resets`.
- Install `asqueel[migration]` for schema migrations. The extra includes the Rust engine and requires Asqueel Migration 0.7.4 or newer. Rust is the default migration engine.
- Check stored expressions against the updated grammar. SQL comments and dollar-quoted text are preserved. Malformed projections and multiple statements are rejected.

## [0.12.1] — 2026-12-28

- Update the bundled Rust compiler to share filtered PostgreSQL aggregates,
  nested pivots and deterministic formula lookups across relation joins.
- Preserve date parameters in independent branches of composed reads.
- Decode quoted aggregate aliases once before adapter quoting in the Python compiler.

## [0.12.0] — 2026-12-23

### Cached selections

- Query PostgreSQL and SQLite snapshots with projected relations, grouped
  totals, HAVING, distinct reads and counts before pagination. Run migrate()
  to add projection metadata and refresh existing snapshots for navigation.

### Model validation

- Reject explicit PostgreSQL `citext` primary keys and relation keys, including virtual relations.

### Changed

- Use the shared Rust compiler by default for reads, with PostgreSQL
  optimization. Choose `read_compiler="rust_raw"` for unoptimized reads or
  `read_compiler="python"` for the Python implementation. A missing native
  library raises an error on first use. Writes and migration are unchanged.
- Refresh native reads after edits to declared column attributes and preserve
  Python `datetime.time` values when binding query parameters.
- Synchronize the expression inspector and verify native sources and locks.

## [0.11.1] — 2026-12-22

### Added

- Select the optional Rust schema migration engine with
  `root.db(migration_engine="rust")`. Python remains the default.
  The migration and development extras now require asqueel-migration 0.7.0.
  The optional migration binding is distributed separately from the native
  query compiler.

### Fixed

- Preserve quoted result aliases such as `$id AS "a$$b"` in SQL and
  result metadata. Keep spacing, field names, relation paths and macro
  text inside quoted aliases literal.
- Check the exact RESTRICT error for the PostgreSQL server version
  and verify referenced attachment files after rollback (#142).

## [0.11.0] — 2026-12-20

### Upgrade from 0.10.13

- **Breaking:** replace `@relation.aggr(...)` with `@relation.aggregate(...)`
  in projections, ordered aggregates and pivots. The `subQueryColumn`
  keyword stays `aggr=`. Python remains the default read compiler.

### Fixed

- Each option controls the placement of its generated columns, including
  search fields added together with their source columns.
- Keep vector-distance result metadata consistent across projections.


### Added

- Inspect clauses and Python query composition without execution using
  `asqueel.grammar.inspect_clause` and `inspect_query`. The optional native
  inspector returns ordered Bags with UTF-8 byte ranges and diagnostics.

- Add experimental PostgreSQL reads with the integrated Rust optimizer
  via `AsqueelDb(config, read_compiler="rust")`. Use `"rust_raw"` for
  translation alone. A native wheel can bundle the library, with
  `ASQUEEL_RAW_LIBRARY` available as an explicit override. Native reads
  accept calendar dates and never fall back to the Python compiler.
  Python remains the default.

- Document the Python query and composition grammar in downloadable EBNF, including CTEs, set operations and search constructors.

- Generate downloadable model and options EBNF from the Python builder grammar
  with `python -m asqueel.grammar_doc`.

- Record immutable per-clause read dependencies on the compiled plan across
  all five adapters. Preserve the existing SQL generation strategies.
- Recognize static year formulas on physical dates through local aliases
  and formula references. Queries use the adapter's year extraction, and
  direct annual pivots can reuse PostgreSQL grouped and paged plans.

### Changed

- Require asqueel-migration 0.6.1 or later. `migrate()` executes directly
  and accepts a reviewed plan or ID via `expected_plan`. The default
  `migration_plan()` still analyzes conversion losses. Use `analyze=False`
  for a structural preview.

## [0.10.13] — 2026-12-19

### Added

- `@invoices.aggr(count() AS n, sum($total) AS total, pivot=(EXTRACT(YEAR FROM $date), [2022:2026]))`
  expands measures in domain order on all five Python adapters (#75).
  The range includes 2022 through 2025. Explicit lists also work.

### Changed

- Row selectors require a relation, for example
  `@invoices.@($total > 10, order_by=$date DESC).id`. Move standalone
  sources and inline `table=` or `query=` options to a named
  `virtualRelation` in the Python model. Existing `@max` and `@min`
  selectors on relations keep their syntax.
- Examples now declare columns, formulas and indexes directly on the table.
  The explicit collection forms remain supported (#132).
- PostgreSQL shares scalar measures on a virtual relation declared with
  `table=`, including the previous 90 days in benchmark C12 (#127).

## [0.10.12] — 2026-12-19

### Upgrade from 0.10.11

- Replace `@invoices.first($date).id` with `@invoices.@min($date).id`
  and `@invoices.last($date).id` with `@invoices.@max($date).id`.
  The former selectors have been removed. Update every step of a chain.
- Automatic names for relation paths and calls now use `_at_` (#130).
  For example, `@invoices.count()` becomes `_at_invoices_count`.
  Give columns explicit `AS` aliases to preserve application keys or
  disambiguate projections that produce the same name.

### Added

- Inline `@(...)` selectors and virtual relations with `query=`, ordering
  and per-owner limits (#131). A collection can share its selected rows
  across counts, sums, existence tests, row choices and ordered JSON.
  Apply filters before limiting a collection. Deriving another filtered
  relation from a limited collection is unsupported. MySQL and SQL Server
  do not support ordered `to_json`.

- `query.cte(name, materialized=None)` names a reusable SELECT within a
  statement. Derived queries and CTEs can follow inverse and virtual relations
  when their projection preserves the owner key and required source fields.

- `query.fetch(row_factory=...)` supports tuples, dictionaries and callables
  receiving column names as keyword arguments. The default remains `NamedList`.

- `@relation.@min($field, ...)` and `@relation.@max($field, ...)`
  select a related row by one or more ordered fields. Choices can be chained
  across ordinary and virtual relations and reused in projections, filters
  and ordering. The existing scalar `.min()` and `.max()` still return values.

### Changed

- All five adapters reuse matching deterministic `exists()` tests across
  projection, filter and ordering within each SELECT. Independent inputs
  remain separately rebindable. Simple `OR` filters can share a projected
  flag through a derived query or SQL Server's `CROSS APPLY`. Pages ordered
  by parent fields keep their existing access path.

- PostgreSQL can compute additional aggregates such as units sold in the
  same grouped lookup that selects the highest-revenue product (#74).

- Fetching rows now reuses the validated column index and skips the Bag
  conversion pass when no Bag columns are requested. PostgreSQL and SQLite build
  mutable `NamedList` rows directly in the driver.

### Fixed

- SQL Server projects comparisons and compound conditions as numeric
  values and preserves SQL NULL for unknown results.

- A join condition can follow several relations from its target. The
  compiler groups those joins on the right, preserving unmatched owners.

- Join conditions now resolve formula fields against the row that owns the
  relation, including rows selected by `@min` or `@max`. A missing owner
  cannot supply a default key through `COALESCE`.

- SQL Server supports direct `exists()` and `NOT exists()` values in
  projections and sort keys, including after set operations.

- Inverse and virtual relations recognize matching owner keys across
  `UNION ALL`, `UNION`, `INTERSECT` and `EXCEPT`, including nested reads
  and renamed composite key fields.
- SQL Server can count ordered composed queries while preserving sort
  parameters and page limits.

- PostgreSQL shares an unfiltered per-parent `AVG` used as the threshold
  of repeated virtual-relation aggregates, preserving NULL handling.

## [0.10.11] — 2026-12-18

### Added

- PostgreSQL `@relation.first($field).column` and `@relation.last($field).column`
  select one child per parent, reuse identical choices and support chained
  inverse relations with deterministic ties and NULLs last (#74).
- `@relation.exists(...)` tests for matching rows on ordinary and virtual
  to-many relations without multiplying parent rows. Correlated relation
  reads reject unsupported store switches, as inline joins do.
- Scalar `sum`, `avg`, `min`, `max` and `count` calls on ordinary and virtual
  to-many relations support expressions, nesting and `DISTINCT`. PostgreSQL
  reuses compatible measures with `aggr`, which remains projection-only.

### Changed

- PostgreSQL enables extended aggregate sharing (#50) and grouped top-1
  reuse (#74) by default. To restore the earlier plans, set both
  `db.compiler.extended_measures` and `db.compiler.share_grouped_top` to
  `False` before compiling a new query.

## [0.10.10] — 2026-12-18

### Added

- GenroPy-compatible `table.record(pkey=...).output('bag')` with lazy forward,
  reverse one-to-one and collection resolvers, composite keys, custom joins
  and named client metadata ([#121](https://github.com/asqueel-org/asqueel/issues/121)).
  Unsupported store routing raises an explicit error.
- Single-record reads bypass partition, draft and logical deletion filters.
  Authorize access on the server. Collections and `query().fetchRecord()`
  keep their query filters. See [Lazy record Bags](docs/guide/queries.md#lazy-record-bags).

## [0.10.9] — 2026-12-18

### Added

- PostgreSQL `attachments()` with dedicated link tables, a shared file
  registry and a virtual trash emptied by an application-scheduled callback.
  Link an existing file across packages by ID. The last physical unlink
  starts retention. External files and URLs stay outside automatic cleanup.
  See [Attachments](docs/guide/attachments.md) for scheduling and retry behavior.

## [0.10.8] — 2026-12-18

### Added

- PostgreSQL entity numbering with transactional series, calendar periods,
  strict manual codes, drafts and optional recycling. Active rules add
  `_asql_.counter` and `_asql_.counter_block` to the migration plan.
  See [Moving from Genropy](docs/guide/for-genropy.md) before importing data.

## [0.10.7] — 2026-12-18

### Added

- Optional HNSW and IVFFlat cosine indexes on embedding fields and PostgreSQL
  operator classes per index key via `index(opclasses=...)`.
- Legacy PostgreSQL `#VECQUERY` and `#VECRANK` channels and source-table
  `hybridQuery()` with reciprocal rank fusion or text-only candidate reranking.
- PostgreSQL embedding profiles and per-field pgvector storage, pending
  jobs for an external scheduler, guarded result writes and cosine search.

### Changed

- Raise the minimum `asqueel-migration` version to 0.6.0 for the `migration`
  and `dev` extras to preserve vector dimensions and per-key operator classes.

## [0.10.6] — 2026-12-17

### Added

- PostgreSQL full-text search with local GIN indexes or a shared document
  catalog, query macros, ranking and snippets. Catalog functions and
  triggers are part of the exported migration model.
- Optional parent links for shared documents, including moves, detachments
  and reconfiguration. Source and parent filters apply to catalog queries.

### Changed

- The `migration` and `dev` extras require `asqueel-migration>=0.5.0`.
  Review the migration plan before enabling the catalog on existing data.
  Retiring source triggers requires explicit removal permission.

## [0.10.5] — 2026-12-17

### Added

- Encrypt model columns on ORM writes and decode direct projections, aliases
  and related fields on read. Use R for reversible values, Q for deterministic
  equality searches and X for one-way token hashes. X reads as `None` (#115).
- Pass a nonempty `where` mapping to table queries for equality, membership
  and null checks. Q values are encrypted automatically in these filters.
  SQL expressions still require explicitly encrypted Q parameters.

### Compatibility

- Requires `genro-toolbox[crypto]>=0.22.1`. Configure `encryption_key` or
  `GNR_ENCRYPTION_KEY` before using encrypted fields. Q reveals equality.
  Existing data and column sizes are unchanged. Convert plaintext before
  relying on Q searches. Primary keys and partition columns cannot be encrypted.

## [0.10.4] — 2026-12-15

### Added

- Read `query.columns` before fetching rows, even when a query returns no
  records. Each column describes its result name, data type, source and
  display labels in result order. Explicit aliases are preserved (#113).

## [0.10.3] — 2026-12-13

### Added

- Hosts with a request registry can use `AsqueelDb.open_call()` and
  `AsqueelDb.release_call(main)` to own each call's context explicitly.
  A nested call can finish without closing the outer transaction, even when
  acquisition and cleanup run on different workers.

## [0.10.2] — 2026-12-04

### Fixed

- Breaking: the database of a call has a new API (#103). In 0.10.0 a script had
  no block form, and code inside a request could close the database of the
  request. Change your code as follows:
  - Replace `SessionDb` with `ContextDb`.
  - In a script, replace `db.session()` with `mydb = db.open()`. Call
    `mydb.commit()`, then `mydb.close()`. You can also write
    `with db.open() as mydb:`.
  - Replace `db.session('log')` with a `with db.tempEnv(connectionName='log'):`
    block.
  - Remove the calls to the function `asqueel.session(db)`.
- `close()` on a `ContextDb` from `open()` raises `TransactionStateError` when
  work is not committed. Call `commit()` first, or `abort()`. `abort()` rolls
  back the work and ends the object. A `with` block calls `close()` on a normal
  exit and `abort()` on an exception.
- The `ContextDb` that a host gives (`self.db`, `get_db(...)`) has no `close()`,
  no `abort()` and no `with`. The host ends it at the end of the call, with a
  rollback of the work not committed and a warning.
- `get_db()` without a name gives the same object as `db`.

## [0.10.1] — 2026-12-03

### Added

- `SqlQuery.union()`, `unionAll()`, `intersect()` and `except_()` give the set
  operations a name (#93). The operators `+`, `|`, `&` and `-` are their short
  form. A wrapper that forwards attributes by name can now forward the set
  operations.

### Fixed

- PostgreSQL rejected an insert or update when a `sql_value` used a varchar
  record value in a concatenation (#89). The error was SQLSTATE 42P08. Each use
  of a record value inside `sql_value` now has a parameter of its own.

## [0.10.0] — 2026-11-30

### Removed

- Breaking: `SessionDb` no longer supports `with` (#86). `with shared.session() as db:`
  raises `TypeError`. In an application, read the database of the call as
  `self.db`, which the host opens and closes. In a script, open
  `db = shared.session()` and call `db.close()` in a `finally` block.

### Changed

- Breaking: `migrate()` and `migration_plan()` follow the conversion loss rule
  of asqueel-migration 0.4.0. A conversion that loses values is skipped;
  `force=True` writes NULL for each lost value; `backup=True` keeps the originals
  in `<column>_bck`, not in `<column>__<old dtype>`. Read backups from the new
  column name.
- Breaking: an `AS` name that contains capitals is quoted in the SQL. On PostgreSQL the
  rows now use the written name: after `$id AS CamelCase` the field is
  `CamelCase`, no longer `camelcase`. Code that reads the lowercase name must
  read the written name. Lowercase names do not change.
- The `migration` extra requires `asqueel-migration>=0.4.0`, and the `duckdb`
  extra requires `duckdb>=2.0`.
- `allow_removals=True` (CLI `--allow-removals`) also drops indexes, foreign keys
  and tables of the managed schemas.
- The MySQL and SQL Server adapters are no longer experimental. Their test
  folders and the composition tests pass on MySQL 8.4 and SQL Server 2022.
- The `two_schemas` and `test_invoice_pg` examples are package folders.

### Added

- Query composition on every backend. `q.query(...)` selects from the rows of
  `q`, and each level reads the output names of the level below it. The
  operators `a + b`, `a | b`, `a & b` and `a - b` give `UNION`, `UNION ALL`,
  `INTERSECT` and `EXCEPT`. The branches can read different tables. The tests
  run the same cases on PostgreSQL, SQLite, MySQL 8.4, SQL Server 2022 and
  DuckDB. See [query composition](docs/guide/queries.md#compose-reads).
- DuckDB adapter (`implementation='duckdb'`, extra
  `asqueel[duckdb]`), embedded, for reads and writes on a file or in memory.
  See [DuckDB](docs/guide/duckdb.md). `migrate()` works on a DuckDB file.
  On DuckDB a relation without `onUpdate_sql` has no ON UPDATE action; the
  other backends keep `cascade`.
- An outer query can follow a relation, `@alias.field`, from a column of a
  composition when every branch exposes the same relation in that position.
  Otherwise the compilation raises `ValueError`.
- Composed queries run with `fetch()`, `count()`, `cursor()`, `servercursor()`,
  `serverfetch()` and `iterfetch()`. They are read-only: `for_update`, cached
  fetch and selection writes raise `UnsupportedFeatureError`.
- `PostgresQueryCompiler`, a subclass of `QueryCompiler`, is the read compiler
  of a PostgreSQL database. It computes the correlated aggregates that a query
  uses two or more times in one `LEFT JOIN LATERAL`. The results do not change.
  The other backends keep one scalar subquery for each aggregate.
- `packages(path=<folder>)` declares one package for each subfolder of
  `<folder>`, loaded from the package layout (`main.py`, `model/<table>.py`).
  See [configuration](docs/guide/configuration.md#load-a-package-folder-in-the-legacy-layout).
- `model/_packages/<package>/<table>.py` contributes to a table of another
  package, after every package declared its own tables.

### Fixed

- `fetchPkeys()` and the default key of `fetchAsDict()`, `fetchAsBag()` and
  `fetchGrouped()` read the column `pkey` added by `addPkeyColumn=True`, else
  the pkey column. When the rows have neither, they raise a `ValueError` that
  says what to select, instead of `KeyError`.
- A Bag written to an `X` column is stored as a GenRoBag document with type
  markers (#68). A Bag with two or more top-level nodes reads back, and integer
  and Decimal values keep their types. `#BAG` and `#BAGCOLS` also read the XML
  fragments that earlier versions stored; their values come back as text.

## [0.9.5] — 2026-10-28

Cached fetch.

### Added

- Cached fetch on PostgreSQL and SQLite, enabled by the db-level option
  `cachedFetch()`, which adds schema `_asql_` with the catalog table
  `_asql_cached_fetch`. See the [cached fetch guide](docs/guide/cached-fetch.md).
- `fetch(destinationName='owner:name')` materializes the rows of a query in
  the database and returns their count; it runs and commits on the separate
  session `'_asql_cached_fetch'`, never on the caller's session.
- `table.cached('owner:name')` reads pages with `query(..., start=, count=)`,
  sorts them in the database with `sort()` and filters them with `search()`.
- `db.cleanup_cached_tables(owner=...)` drops the cached fetches of some owners,
  or of every owner but some (`'!(foo,bar)'`).
- MySQL and SQL Server raise `UnsupportedFeatureError` on every cached-fetch
  call.
- Experimental MySQL adapter (`implementation='mysql'`, extra `asqueel[mysql]`,
  MySQL 8.0.19 or later). The [MySQL guide](docs/guide/mysql.md) lists what it
  refuses. Its tests in `tests/mysql` run on demand, not in CI.
- Experimental SQL Server adapter (`implementation='mssql'`, extra
  `asqueel[mssql]`, SQL Server 2017 or later). The
  [SQL Server guide](docs/guide/mssql.md) lists what it refuses. Its tests in
  `tests/adapter_mssql` run on demand, not in CI.

### Changed

- The write compiler enforces the dialect capabilities (#21). An insert without
  columns raises `UnsupportedFeatureError` on a dialect without
  `default_values`. An insert or update whose values the database decides
  (serial key, default, `sql_value`, generated column) raises on a dialect
  without `returning_insert` / `returning_update`, instead of losing those
  values silently.

## [0.9.0] — 2026-10-26

Runtime for each call.

### Changed

- PostgreSQL: every `%` outside a binding is doubled before execution, also
  when the statement has no parameters (#19). Application SQL that wrote `%%`
  to obtain a literal `%` must now write `%`.
- `AsqueelDb` holds the model and the configuration shared by every call.
  `SessionDb`, exported from `asqueel`, holds the connection, `currentEnv`,
  trigger stack and transaction state of one call (#56).
- The shared `AsqueelDb` holds no connection: `execute`, `commit`, `rollback`
  and table writes on it raise `TransactionStateError`. A closed `SessionDb`
  refuses any use; concurrent use of one `SessionDb` raises.
- Per-thread state is removed: the current session of a call lives in a
  `ContextVar` of the `AsqueelDb`. Each `contextvars` context is a separate
  call; on a reused worker thread, a call whose sessions are closed is followed
  by a new call with new sessions. A `SessionDb` may move between threads of
  its call; concurrent use of one session (a statement, a fetch, a commit, a
  close) raises `TransactionStateError`. Each asyncio task needs a session of
  its own.
- A clean close of a session after a write, or with deferred callbacks still
  queued, rolls back and logs a warning on the `asqueel.application` logger;
  a session that only read closes without it, and a close by exception rolls
  back without it. A close refused while a statement or a commit is in
  progress changes nothing.
- A session of an `AsqueelDb` subclass has the subclass's methods, but the
  subclass's `__init__` does not run for it: instance state lives on the
  shared database, reached as `session.shared`.
- `closeConnection()` keeps its meaning on a `SessionDb`: roll back, close the
  connection, the next statement opens a new one.
- `tempEnv(connectionName='x')` runs the block's statements on the connection
  of the call's session `x`, opened on first use on the configured connection
  `x` (`main` when the recipe declares no named connection), as before; it
  closes with the session that opened it. `db.session('x', target='x')` opens
  the same session explicitly.
- SQLite `:memory:`: the `AsqueelDb` keeps one connection and lends it to one
  session at a time; a second open session raises `TransactionStateError`.
  `closeConnection()`, the close of a session and `migrate()` keep its data,
  `AsqueelDb.close()` discards it; work a session left uncommitted is rolled
  back when the connection is lent again. SQLite connects with
  `check_same_thread=False`.
- `AsqueelDbMixin`: `owner.db` and `owner.get_db(name)` return the main
  `SessionDb` of the call; `release_databases()` closes the sessions of the
  calls the owner opened, the named ones included, also when the application
  already closed the main one. A session that refuses to close stays tracked
  and the next release closes it. `taken_databases` lists `SessionDb`
  instances.
- pgbouncer is supported in `session` pool mode only.
- Deprecated: the module-level `asqueel.session(db, **env)`, now an alias of
  `db.session(**env)`, kept for this release only.

### Added

- `db.session(name=None, *, target='main', **env)` returns the `SessionDb` of
  the current call: the main one (`'_main_connection'`) or the one called
  `name`, connected to the configured connection `target`. `SessionDb.close()`
  rolls back and closes it; a `SessionDb` is a context manager closing at exit.
  `AsqueelDb.close()` closes every open session of the database.

### Fixed

- An update whose record has a key named `__pkey__N` raises `ValueError`
  instead of binding it over the primary key (#24).

## [0.8.0] — 2026-10-25

Legacy grammar names and TYTX sources.

### Changed

- `db.migration_plan()` returns the dict of `asqueel_migration.plan_migration()`
  (`sql`, `warnings`, `skipped`, `empty`, ...); `db.migrate()` returns the dict of
  `asqueel_migration.apply_migration()`. The `MigrationPlan` class is removed:
  `plan.commands` becomes `plan['sql']`, `plan.empty` becomes `plan['empty']`.
- Table options take the legacy names: `sys_fields` becomes `sysFields`,
  `auto_counter` becomes `counter`, `relative_index` becomes `relidx`,
  `dynamic_fields` becomes `df` (table option and column element),
  `full_update` becomes `fullUpd`, `system_records` becomes `sysrecords`.
  The old names are no longer in the grammar.
- `schemas` and `schema` leave the grammar: a model starts only from
  `packages().package(...)`. A former `schemas().schema('x', sqlname='p')`
  becomes `packages().package('x', sqlschema='p', sqlprefix=False)`.
  `SqlModelReader` mounts one such package per schema of the structure; a
  multi-column primary key becomes a `compositeColumn` named as the pkey.
- `relation` takes the legacy parameter names: `to` becomes `related_column`,
  `case_insensitive` becomes `insensitive`.
- A table gets its own class only from the package layout:
  `package(name, path=<folder>)` loads `<folder>/model/<table>.py`, whose
  `Table` class, combined with `SqlTable`, is the runtime table.
- Require `asqueel-migration>=0.3.5`. Its reader introspects generated columns
  on SQLite and PostgreSQL and borrows a SQLite `:memory:` connection; its
  service plans and applies the migration with `force`, `backup` and the backup
  report.
- Without `x_identity`, `ResultColumn.source` is the column fullname.
- The grammar checks `retention.days >= 0`, `hierarchical.depth >= 1`,
  `driver.connect_timeout`, `driver.timeout` and `driver.cached_statements >= 0`
  and a string `package.sqlprefix` (nonempty, no trailing `_`) at declaration;
  a violation raises the genro_builders `ValueError("Validation failed: ...")`.
- `column` declares the six `sql_pg_*` and `sql_sqlite_*` parameters
  explicitly; `validate_*` stays the only open attribute family.
- `SqlModelValidator` keeps only the referential checks. The composed
  source is re-validated node by node against the grammar, so an attribute
  outside it raises even when written after the call: by `set_attr`, by
  `Package.config_attributes()` or by `custom_type_<dtype>()` of a package layout.
- A package layout module runs once per model build and is registered in
  `sys.modules`; `hierarchicalHandler` exists only on hierarchical tables.
- `SqlModelReader` refuses the logical dtypes `P`, `X` and `Z` in a physical
  structure.
- `connection_settings` moves from `asqueel.configuration` to `asqueel.runtime`.

### Removed

- Remove the internal copies of those features: the modules
  `asqueel.sqlite_migration`, `asqueel.generated_migration` and
  `asqueel._memory_migration`.
- The table options `record_hash`, `audit`, `protection` and `attachments`
  leave the grammar with their expansions; declaring them raises
  `AttributeError`. A model that used them declares the columns it needs.
- The `x_*` parameters leave the grammar: `table` loses `x_table_class`,
  `x_expanded_legacy` and `x_logical_pkey`; the columns lose `x_identity` and
  `x_generation`; `relation` loses `x_weak`, `x_canonical` and `x_name`. The
  source and the live model carry no `x_*` attribute.
- The module `asqueel.legacy_source` (the expanded legacy XML loader) is removed.

### Added

- A recipe source is saved with `recipe.source.to_tytx()` and loaded with
  `AsqueelDb('<file>.tytx')`: the `db` node is replayed into a new recipe, so the
  grammar validates it. `SqlSourceBag` is registered as a TYTX subtype;
  environment resolvers stay resolvers. Requires `genro-tytx>=0.16.4`.

## [0.7.0] — 2026-10-23

Consolidation and unified model candidate.

### Changed

- One object renderer, mode `objects`, declared on `SqlBuilder` and reached only
  through `AsqueelDb(source)`, which renders the composed recipe into the
  database (`recipe.render(target=db)`); `recipe.render()` without a database
  raises `TypeError`. Removed: `build_database` (use `AsqueelDb`),
  `resolve_model` (use `AsqueelDb(source).model`), the `objects_tree` mode and
  `renderer_objects_tree`, `SqlRenderer` and `renderer_sql`, the modules
  `asqueel.model`, `asqueel.renderer` and `asqueel.object_renderer`, and the
  `objects_tree` migration artifact and its export script.
- The migration structure is rendered from the source by `SqlMigrationRenderer`,
  a genro-builders renderer declared as `renderer_migration` on `SqlBuilder`:
  `recipe.render(mode='migration', foreignKeys=True)`. `sqlname` on schemas,
  tables and columns is always applied. Removed: `to_physical_builder` and the
  modules `asqueel.projection` and `asqueel.object_tree_projection`;
  `SqlMigrationRenderer(builder).render()` becomes `builder.render(mode='migration')`.
- One database class, built before its model: `AsqueelDb` exists
  first, then the objects renderer builds `DbModel(db)` into it with
  `model.build(fragment)`. `SqlTable(tblobj)` takes the table object only; the
  database is `tblobj.db`. The environment lives on the database:
  `AsqueelDb(source, environment=)` takes a mapping of defaults and
  `db.environment_snapshot()` returns the detached copy. A subclass of `AsqueelDb`
  may declare `main(self, root)` and is then called without a source. Removed:
  `Database` (an `AsqueelDb` over a recipe with no package executes statements),
  `SqlDatabase`, `SqlEnvironment`, `ApplicationEnvironment`, `DbDatabaseObj`,
  `db.environment`, and the environment-type check of `session(db)`.
- The Python recipe is rendered from the source by `SqlPythonEmitter`, a
  genro-builders renderer declared as `renderer_python` on `SqlBuilder`:
  `recipe.render(mode='python', class_name='ImportedDatabase')`. Removed:
  the `SqlPythonEmitter.emit` method.
- `read_only` is spelled `readOnly`.
- Use the hierarchical `DbModel` for authored models, SELECT/write compilation
  and physical migration projection.

### Removed

- Remove the disconnected `ResolvedModel`, `Column`, `Table` and `Relation`
  descriptors and their separate migration projection.
- Remove the catalog import (`inspect_postgres`, `CatalogProvider`) and the model
  JSON codec (`model_to_json`, `model_from_json`). Reading a model from a database
  belongs to asqueel-migration; the recipe source will be saved as TYTX.

### Fixed

- Preserve parameter-like text inside SQL strings, quoted identifiers and comments,
  including scoped formula bindings and environment parameters (#35).

## [0.6.3] — 2026-10-21

### Changed

- Remove upper version bounds on internal tools (Builders, Bag and Migration).

## [0.6.2] — 2026-10-21

### Fixed

- Preserve explicit column and relation defaults independently of other
  declarations. In particular, `sys_fields()` keeps `indexed=False` after
  unrelated columns are added, including in migration output.

## [0.6.1] — 2026-10-20

### Added

- Execute standalone `auto_counter` and `relative_index` options, column
  defaults and `read_only`/`unmodifiable` checks in the ordinary write cycle.
- Maintain hierarchies with custom parent/counter fields and linked master
  roots; serialize structural changes, reject cycles and refresh paths after
  before-hooks. Preserve cascade rollback and skip descendants already deleted.
- Apply physical `partition_<field>` scopes to insert/update/delete, including
  direct SQL APIs, with an explicit `ignore_partition=True` bypass.
- Introspect SQLite generated columns (including in-memory databases), keep
  generated values out of ordinary UPDATE assignments, and refuse migration
  plans that would silently ignore changed generated expressions.

## [0.6.0] — 2026-10-20

### Changed

- SQLite schema files change name: each attached schema is
  `<schema>.db` in the folder of the main file, no longer `<stem>_<schema>.db`.
  An existing SQLite database needs its schema files renamed. A missing main
  file gets its folder created.
- Every relation on a physical column indexes its columns, also with
  `foreign_key=False` (`indexed=False` skips it); a relation to target columns
  other than the target pkey also indexes them on the target table. A column
  that is part of the pkey gets no index, as legacy. The first migration after
  the upgrade therefore adds `CREATE INDEX` commands for relations without a
  foreign key, for non-pkey targets and for `indexed={...}` options.
- `indexed={...}` options that differ from an explicit `index()` on the same
  columns raise `UnsupportedFeatureError`; so does a partial or non-btree
  explicit index on a relation target that needs a full one.
- `vacuum()` on SQLite runs `VACUUM` on every attached schema, not only `main`.
- SQLite DDL declares the legacy type names (`character varying`, `character`,
  `timestamp`, `time`); requires asqueel-migration 0.3.1.
- `deferToCommit` and `deferAfterCommit` queues live in `currentEnv`, under the
  keys `to_commit_defer_calls__main_db_<connectionName>` and
  `after_commit_defer_calls__main_db_<connectionName>`; `clearCurrentEnv()` drops them. `deferredRaise` keeps its
  exceptions in `currentEnv['_pendingExceptions__main_db_<connectionName>']`,
  one list per named connection.
- `AsqueelDbMixin` enters `session(db)` at the first take of a database during
  a call and leaves it in `release_databases()`.
- `fetch()` returns mutable Toolbox `NamedList` rows, with access by column name
  and position, on both PostgreSQL and SQLite. Code requiring actual `dict` rows
  must explicitly convert them, for example with `dict(row.items())`.
- Dependency baseline: `genro-bag>=0.28.0,<0.29`,
  `genro-builders>=0.29.0,<0.30` and optional
  `asqueel-migration>=0.3.1,<0.4`. See `RELEASING.md`.

### Added

- Data files: `query(...).fetch(destination=)` writes the rows to a CSV, JSON
  or TYTX file in blocks and returns the row count; `table.sql_insert(file)`
  inserts such a file in blocks. The format comes from the extension or
  `format=`. `adapt=` (default on for files) converts untyped values through
  the overridable `table.adaptRecord(record)`.
- SQLite `:memory:` migrations reuse the application's connection, preserving
  tables and data across planning, DDL and verification without creating files.
  `reloadModel(source)` lets an idle, exclusively used in-memory REPL session
  adopt an updated model before migrating again; a relation added to an
  existing table migrates with `foreignKeys=False`. Old table/query
  handles are invalidated; pending work must be committed or rolled back first.
- Native model source, option expansion and migration JSON cover the 74 included
  `test_invoice_pg` models. The hierarchical object renderer and its query
  compiler coexist with the previous renderer/compiler.
- Hierarchical SELECT compilation and fetch/count use the model's relation tree,
  formulas and subqueries. To-many operations still have no implemented handlers.
- Symbolic WHERE parameters on the hierarchical compiler retain legacy
  `embedFieldPars` behavior; the previous compiler binds those strings literally.
  See [the parameter guide](docs/guide/queries.md#symbolic-parameters-and-external-values)
  for external values and the legacy escape convention.
- `onDelete_sql`/`onUpdate_sql` accept the legacy abbreviations `C`, `R`, `N`,
  `SN`, `SD`, in any case.
- `column(indexed={...})` carries the index options: `unique`, `method`,
  `where`, `tablespace`, `sorting`, `with_<name>`. `unique` without `where`
  makes the column unique instead of creating an index.
- `migration_plan()` and `migrate()` take `foreignKeys`, `force` and `backup`;
  the CLI `db plan|apply` takes `--no-foreign-keys`, `--force`, `--backup`. A
  conversion on a filled column without `force` raises `MigrationError`, and so
  does an error while applying the DDL. With `backup`, a kept backup column
  adds a warning to the returned plan and does not fail the final re-check.
  `SqlMigrationRenderer` takes `foreignKeys`.
- SQLite connection option `foreignKeys` (default `True`): `False` runs
  `PRAGMA foreign_keys = OFF`. PostgreSQL refuses it.
- Connection lifecycle. `session(db, **env)` is the unit of work
  outside a request: entry clears `currentEnv` and applies `env`, exit calls
  `closeConnection()`, also when the body raises. `closeConnection()` rolls
  back what was not committed and closes every named connection of the
  thread; the database stays usable.
- Package configuration renders to live model objects and migration JSON.
  Package schemas follow the legacy rules; table and column declarations
  retain labels, captions and the other attributes their grammar declares; an
  attribute outside the grammar raises. Existing Builders resolvers supply
  external or calculated values.
- Expand structural options, including system fields, hierarchies, counters,
  dynamic fields, audit and attachments, before resolving cross-table relations
  and aliases. Other options remain declarations on the completed model.
- Produce migration data from the completed objects without reading an expanded
  legacy source or repeating option expansion. Normalize logical types at the
  physical projection boundary.
- Include the native `test_invoice_pg` example: 74 tables across sys, adm and
  invc, 789 physical columns, 522 virtual columns, 58 foreign keys and 282 indexes.
  Its migration JSON equals the legacy oracle after excluding `sys.locked_record`.
- Keep `validate_*` as column validations; `validate_values` deliberately replaces
  legacy `values`. `sys_fields(syscode=True)` adds an indexed UNIQUE column
  without reintroducing system records.

### Removed

- Removed in favour of `session(db)` and `closeConnection()`: `close()`,
  `with db:` (also `with build_database(...) as db:`), `acquire()`, the
  `outcome` property and the error class raised by a closed database.

## [0.5.2] — 2026-10-12

### Changed

- Accept `asqueel-migration>=0.1.2,<0.3`, including the 0.2 series used by
  Asqueel DB Manager. The migration engine remains an optional dependency;
  Asqueel does not require Kajenn or DB Manager to migrate a database.

## [0.5.1] — 2026-10-10

### Changed

- `asqueel db plan/apply` use the same methods as `migration_plan()` and
  `migrate()`. Changed behaviour: `db apply` now exits 1, naming the skipped
  changes, instead of 0 with a warning.
- `asqueel-migration` is required as `>=0.1.2,<0.2`.
- The CLI install hint asks for `asqueel[migration]`, and for
  `asqueel[postgresql]` only on PostgreSQL.

### Added

- Migrate from Python. `AsqueelDb.migration_plan()` compares the model with the
  live database and returns a plan (`commands`, `warnings`,
  `skipped`, `empty`) without changing anything; `AsqueelDb.migrate()` applies
  it. `migrate()` refuses before any DDL when the backend cannot apply a change
  (for example a column type change on SQLite) and raises `MigrationError` when
  differences remain afterwards. Both work for a `db` node mounted in a host
  configuration. See "Migrate from Python" in the
  [migrations guide](docs/guide/migrations.md).
- Databases per call. `AsqueelDb.acquire` took a database for the current
  call: the first take on a thread cleared `currentEnv`, and `closeConnection()`
  ended the take. It was removed later in favour of `session(db)`.
  `AsqueelDbMixin` gives a server and its applications databases by name
  (`set_asqueel_db`, `db`, `get_db` with `app:db` names) and closes the ones
  taken through an owner (`release_databases`). See "Own databases in a server
  and its applications" in the
  [configuration grammars guide](docs/guide/configuration-grammars.md).

## [0.5.0] — 2026-10-10

### Changed

- Changed messages: the compiler reports `Unsupported asqueel expression syntax`
  (was `Genro`), and the catalog importer warns that a type `has no asqueel code`
  (was `Genro code`). Code matching those texts must be updated.

### Added

- A host configuration can declare Asqueel databases in place. `AsqueelDb.grammar`
  is `SqlDatabaseConfig`: a host mounts it on an element with
  `_meta={"subbuilder": "db_class:grammar"}` and writes the database under that
  element starting from `db()`. `AsqueelDb(node)` builds the database from the
  resulting `db` node; model and connection settings equal those of a standalone
  recipe calling the same function. See "Mount Asqueel in a host configuration"
  in the [configuration grammars guide](docs/guide/configuration-grammars.md).

## [0.4.0] — 2026-10-01

### Changed

- Breaking: the `params=` mapping argument is removed from every public query,
  record, write and compiler entry point, and from formula subquery definitions.
  Pass parameters as keyword arguments (`minimum=100`) or as the legacy-named
  `sqlparams={...}` mapping. A leftover `params=` on `query()` is reported as an
  unused keyword binding; on the write and compiler methods it is a `TypeError`.
- Ordinary update/delete now always require exactly one record and a declared
  primary key, independently of hooks. Existing multi-row callers must explicitly
  use raw_update/raw_delete when bypassing Python table triggers is intended.
- raw_insert accepts a mapping or a list, with combined results and no implicit
  commits. Raw predicates remain multi-row even with shared DB hooks; those hooks
  receive supplied operation data, without a loaded old-record snapshot.
- Connection implementation now inherits the DB setting unless explicitly
  overridden, so a SQLite DB cannot silently take the PostgreSQL default.
- Date and locale defaults follow the documented context-only contract, without
  Babel or locale validation.

### Added

- `IN :ids` and `NOT IN :ids` bind a collection (`list`, `tuple`, `set`,
  `frozenset`) as one parameter per member, in compiled queries and in direct
  SQL. An empty collection renders an operand-free form that never emits
  `IN ()`. Mixing one parameter between collection and scalar position is an
  error. PostgreSQL `= ANY(:ids)` with a list keeps binding one array parameter.
- Queries accept `distinct`, `group_by` and `having`, resolved like `where`.
  Unsupported combinations — `having` without `group_by`, `group_by='*'`,
  `for_update` or `exclude_logical_deleted='mark'` with distinct/grouping, and
  an ORDER BY item that DISTINCT cannot project — raise
  `UnsupportedFeatureError` on both backends.
- `SqlQuery.count()` is implemented: one statement, a Python `int`, row policies
  applied as for `fetch()`, ORDER BY dropped and `for_update` ignored. It wraps
  the select in a subquery when the projections are not plain column references,
  and rejects a query carrying `limit` or `offset`.

### Removed

- Removed the internal Session entity. Database directly owns execution,
  completion, callbacks and cleanup; named connections keep only per-thread data.

### Fixed

- Fixed composite foreign-key projection into migration metadata, including
  unnamed relations and remapped physical columns.
- Callback exceptions reach the application, which owns recovery and cleanup.

## [0.3.0] — 2026-09-30

This release changes transaction completion in the former low-level runtime:
callers must now commit or roll back explicitly.

### Changed

- One execution implementation for AsqueelDb and the lower-level facades. Direct
  SQL supports bound `:name` and environment parameters. Execute never commits
  automatically; transaction objects and connection contexts have been removed.
- Environment, named connections and write state are isolated per thread.
  Each worker releases its own connections with `closeConnection()` or `close()`.
- Write orchestration lives on the DB. Table methods delegate; raw variants skip
  table hooks but retain shared DB hooks and change tracking. Extension points
  are documented in the [hook guide](docs/guide/hooks.md).
- AsqueelDb copies supplied environment defaults per thread. Standalone executors
  can still share an explicitly supplied SqlEnvironment with a compiler.

### Added

- SQLite runtime and CLI migration support reuse the existing migration adapter.
  Attached schema files and immediate transactions have explicit concurrency and
  DDL limitations; see the [SQLite guide](docs/guide/sqlite.md).

## [0.2.0] — 2026-09-30

### Added

- `AsqueelDb("name")` is the public configured database class. The previous
  `build_database(...)` factory remains available for compatibility.
- Register configuration folders under `~/.asqueel`, or relocate the registry
  with `ASQUEEL_HOME`. Registry cards store paths, not credentials.
- Declare the singleton `connection` section using standard `EnvResolver`
  attributes. Existing `conninfo` / `connect_kwargs` recipes remain supported.
- Use the `asqueel` CLI to check configurations, plan/apply PostgreSQL
  migrations and open a Python console with `db` available. See the
  [CLI guide](docs/guide/cli.md).
- Follow the executable [two-schema example](docs/guide/two-schemas.md), covering
  users, access logs, customers, products, invoices and rows with separate
  model/logic.

### Fixed

- Python write failures are attributed to the correct connection; stale SQL
  exceptions cannot bypass rollback-only protection, and database scope
  cleanup preserves the original exception if cleanup also fails.
