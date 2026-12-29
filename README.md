# Asqueel

[![PyPI](https://img.shields.io/pypi/v/asqueel)](https://pypi.org/project/asqueel/)
[![Tests](https://github.com/asqueel-org/asqueel/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/asqueel-org/asqueel/actions/workflows/tests.yml)
[![Codecov](https://codecov.io/gh/asqueel-org/asqueel/branch/main/graph/badge.svg)](https://app.codecov.io/gh/asqueel-org/asqueel)
[![Documentation](https://img.shields.io/readthedocs/asqueel?version=latest)](https://asqueel.readthedocs.io/en/latest/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/asqueel-org/asqueel/blob/main/pyproject.toml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](https://github.com/asqueel-org/asqueel/blob/main/LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/asqueel-org/asqueel/main/assets/asqueel/svg/asqueel-wordmark-inverse.svg">
  <img src="https://raw.githubusercontent.com/asqueel-org/asqueel/main/assets/asqueel/svg/asqueel-wordmark-primary.svg" alt="Asqueel" width="360">
</picture>

## Define it once. Query it by name.

Asqueel is a Python database library with a declarative query language.
Give business concepts names in your model so that other developers can
use them in reports, application logic and user interfaces.

Suppose you want invoices above **each customer’s own average**.
In the customer model, define a calculated field over the existing
`@invoices` relationship.

```python
customer.formulaColumn("avg_total", sql_formula="@invoices.avg($total)")
```

Now start from invoices. Follow `@customer_id` to show the average beside
each invoice and use that same value to filter the rows.

```python
invoices = db.table("invc.invoice")
query = invoices.query(
    columns="$inv_number, $total, @customer_id.avg_total AS customer_average",
    where="$total > @customer_id.avg_total",
    order_by="$total DESC",
)
print(query.compiled.sql)
```

`$` names a field on the current table. `@` follows a relationship.
The report author can use `avg_total` like a stored field. If the definition
changes, both the displayed average and the filter follow it.

You can compose the model across several levels. An alias can name a path,
a formula can use that alias, and a virtual relationship can filter rows
using the formula. In [the customer report](https://asqueel.org/benchmark/c11/#asqueel),
`@large_invoices` uses that same average. A new query can count those invoices
or sum their totals without rebuilding the rule.

Python, JavaScript and Rust share a Rust query compiler. In Python it compiles
reads by default. [Explore the compiler](https://asqueel.org/technical/#explorer)
to inspect the abstract syntax tree (AST) and SQL. We use the
[benchmark](https://asqueel.org/benchmark/) to identify unnecessary work and
measure the effect of compiler changes.

Asqueel is a standalone
library. It supports PostgreSQL, SQLite, [MySQL](docs/guide/mysql.md), [SQL Server](docs/guide/mssql.md)
and [DuckDB](docs/guide/duckdb.md), with explicit writes and transaction completion. Start with [What is Asqueel?](docs/guide/overview.md)
for the approach and an example. The manual also covers planned capabilities;
[Current status](docs/guide/limitations.md) identifies what works today and what
remains to be implemented.

The hierarchical model supports SELECT compilation and fetch/count execution,
including to-one relations, formulas, subqueries, filters and aggregates over
to-many relations. A query can select from another query, and the operators
`+`, `|`, `&`, `-` combine queries as `UNION`, `UNION ALL`, `INTERSECT` and
`EXCEPT`; see [queries](docs/guide/queries.md#compose-reads). Rows are mutable
Toolbox NamedList rows on PostgreSQL and SQLite.

## Install

The [release notes](docs/guide/release-notes.md) list what each version delivers
and the compiler/runtime behaviour still deferred. The
[native source example](examples/test_invoice_pg/README.md) shows native package
configuration → live model objects → migration JSON on 74 `test_invoice_pg`
tables across sys, adm and invc.

```sh
python -m pip install "asqueel[postgresql]"
```

Use `asqueel` for model building and offline compilation only. Add the
`migration` extra to use the separate schema migration integration. From a
checkout, run `python -m pip install -e ".[postgresql]"` in the repository root.

Reads use the shared Rust compiler by default. PostgreSQL also enables
query optimization. Install a native platform wheel or point
`ASQUEEL_RAW_LIBRARY` at the matching library. For a Python-only installation,
pass `read_compiler="python"` to `AsqueelDb`. See the
[compiler guide](docs/guide/compiler.md#native-reads) for the available modes.

## Build an application database

Declare the model and connection configuration in one recipe:

```python
from asqueel import SqlDatabaseConfig, AsqueelDb


class Shop(SqlDatabaseConfig):
    def main(self, root):
        db = root.db("shop", conninfo="dbname=shop")
        customer = db.packages().package("sales", sqlschema="sales", sqlprefix=False).tables().table("customer", pkey="id")
        customer.column("id", dtype="L")
        customer.column("name", dtype="T", name_long="Customer name")


db = AsqueelDb(Shop)
with db.open() as mydb:
    customer = mydb.table("sales.customer")
    query = customer.query(
        columns="$id, $name", where="$id >= :minimum_id",
        minimum_id=1, order_by="$id",
    )
    print(query.sqltext)  # Compiles without opening a connection.
    print(query.columns)
db.close()

```

For a native `table.query(...)`, `query.columns` describes the result in
projection order without executing SQL, even when no rows match. Each entry
has five keys. `name` is the actual row key, `dtype` the model type, `source`
the fully qualified model column, and `name_long` and `name_short` the declared
labels. Unavailable attributes are `None`. For a computed SQL expression
such as `$price * 2 AS doubled`, only `name` is guaranteed.

The compiler names `@state.name` as `_at_state_name`. With `@state.name AS StateName`,
the key is `StateName` instead. Use distinct aliases for unambiguous row access.
`query.fetch()` returns a list of mutable Toolbox `NamedList` records with
name and position access, or `[]`.
A null value keeps its key.

`AsqueelDb` holds the model and configuration shared by every call. `db.open()` gives a new
`ContextDb`: the database of one call, with its connection, environment and
transaction. Table writes and reads share the connection of the `ContextDb`,
which opens at the first statement. Use `mydb.commit()` and `mydb.rollback()`.
`mydb.close()` ends the `ContextDb` and raises when work is not committed;
`mydb.abort()` rolls back that work and ends it. In a request the host gives
the `ContextDb` of the call as `self.db` and ends it at the end of the call.

Construction does not connect or create tables. The
[runnable quickstart](docs/guide/quickstart.md) includes explicit disposable
schema setup and cleanup. [Configuration](docs/guide/configuration.md) explains
layered recipes and live table objects. The separate compiler and low-level
runtime remain available for advanced integrations.

Query expressions are application code; pass external values through parameters
rather than SQL interpolation.

## Configure, migrate and explore a complete example

The [two-schema example](docs/guide/two-schemas.md) separates configuration
from two package folders, one per SQL schema: each table module declares its
table and holds its business logic. It includes users/access logs and
customers/products/invoices/rows, with `EnvResolver` connection settings.

From this source checkout:

```sh
python -m pip install -e ".[postgresql,migration]"
asqueel register gestionale ./examples/two_schemas
asqueel check gestionale
asqueel db plan gestionale
asqueel db apply gestionale
asqueel shell gestionale
```

Set the example's `PG*` environment variables for your PostgreSQL server before
`plan`/`apply`; the database account must have the required privileges. `check`
is offline. The registry in `~/.asqueel` stores the folder path, not credentials.
The console provides `db`; the same name works with `AsqueelDb("gestionale")`
in Python. See the [complete walkthrough](docs/guide/two-schemas.md) and
[CLI reference](docs/guide/cli.md) for setup, migrations and transaction behavior.

## Learn and use Asqueel

Start with [What is Asqueel?](docs/guide/overview.md) and
[the object model](docs/guide/concepts.md), run the
[quickstart](docs/guide/quickstart.md), then follow the
[customers and invoices tutorial](docs/guide/tutorial.md). The tutorial includes a
[complete runnable script](docs/guide/_examples/shop_tutorial.py) with assertions,
transaction examples and disposable-schema cleanup.

| You want to… | Read |
|---|---|
| Run the two-schema example, migrate it and open a console | [Complete example](docs/guide/two-schemas.md) and [CLI](docs/guide/cli.md) |
| Configure an application and render live objects | [Configuration](docs/guide/configuration.md) |
| Declare names, relations, aliases and UI metadata | [Models](docs/guide/models.md) |
| Read data, compose queries or load exactly one record | [Queries](docs/guide/queries.md) |
| Materialize a query in the database and read it by pages | [Cached fetch](docs/guide/cached-fetch.md) |
| Insert, update or delete | [Writes](docs/guide/writes.md) and [transactions](docs/guide/transactions.md) |
| Add business behavior | [Table hooks](docs/guide/hooks.md) |
| Define computed values and correlated subqueries | [Formulas](docs/guide/formulas.md) |
| Scope data by organization, draft or deletion state | [Environment](docs/guide/environment.md) and [row policies](docs/guide/row-policies.md) |
| Manage the database schema | [Migrations](docs/guide/migrations.md) |
| Come from SQLAlchemy | [For SQLAlchemy users](docs/guide/for-sqlalchemy.md) |
| Come from Django | [For Django users](docs/guide/for-django.md) |
| Come from Peewee | [For Peewee users](docs/guide/for-peewee.md) |
| Look up a call or diagnose a problem | [API cheat sheet](docs/guide/cheatsheet.md) and [troubleshooting](docs/guide/troubleshooting.md) |

For advanced integration, see [cascading grammars](docs/guide/configuration-grammars.md),
[the compiler](docs/guide/compiler.md), [low-level execution](docs/guide/low-level-runtime.md)
and [adapters](docs/guide/adapters.md).

The public Sphinx site contains these English guides and the API reference.
To build it locally:

```sh
python -m pip install -e ".[docs]"
python -m sphinx -W --keep-going -b html docs docs/_build/html
```

Open `docs/_build/html/index.html`. Internal design notes remain in the repository
and are excluded from the public documentation build.

## Development checkout

For development with the migration integration, install its checkout and Asqueel
with the development dependencies (replace the example path with your checkout):

```sh
pip install -e "../asqueel-migration[postgresql,validation]" -e ".[dev]"
```

## License

Apache License 2.0 — Copyright Softwell S.r.l.

SQLite configuration and runtime limitations are described in the [SQLite guide](docs/guide/sqlite.md).
