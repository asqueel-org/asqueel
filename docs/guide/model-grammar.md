# Model and options grammar

Use the model grammar to see which declarations fit inside a table. Use the options grammar to check which behaviors belong to a database, connection, package or table.

{download}`Download model.ebnf <model.ebnf>` · {download}`Download options.ebnf <options.ebnf>`

## From Python to the model tree

An invoice refers to a customer and can have attachments. Declare the fields directly on the table.

```python
from asqueel import SqlBuilder

builder = SqlBuilder()
db = builder.source.db("sales")
pkg = db.packages().package("shop")
customer = pkg.table("customer", pkey="id")
customer.column("id", dtype="L")
invoice = pkg.table("invoice", pkey="id")
invoice.column("id", dtype="L")
invoice.column("customer_id", dtype="L").relation("shop.customer.id")
invoice.options().attachments()
```

The same structure in the grammar's notation looks like this. Braces group children. An empty pair of braces means that a declaration accepts children but has none in this example.

```text
db(name="sales") {
  packages() {
    package(name="shop") {
      table(name="customer", pkey="id") {
        column(name="id", dtype="L") {}
      }
      table(name="invoice", pkey="id") {
        column(name="id", dtype="L") {}
        column(name="customer_id", dtype="L") {
          relation(related_column="shop.customer.id")
        }
        options() { attachments() }
      }
    }
  }
}
```

This notation describes a normalized declaration tree. Use the Python calls above in applications. A builder can reopen a singleton, take positional arguments and interleave declarations. To compare it with the grammar, combine reopened containers, name the arguments and group children in production order. Preserve order within each group. This view describes structure only. Keep the original order when applying contributions, overrides and resets.

## Read model.ebnf

The two files use W3C-style EBNF. Start at `model ::= db`. Quoted strings are literal tokens. A space separates terms. Parentheses group terms, `|` separates alternatives, `?` means zero or one and `*` means zero or more. Ignore whitespace between tokens.

- The direct route through `package.table` and `table.column` is the preferred spelling. A group can also use its explicit container, such as `tables`, `columns`, `virtual_columns` or `indexes`. If a recipe mixes both routes, normalize each group to one representation.
- Each required parameter appears by name in signature order. A rule ending in `_arg` lists optional keyword names. Supply each keyword once per call. Defaults and types are defined by the builder signature.
- `VALUE` represents one argument value, including a collection, mapping or expression string. `SUFFIX` completes a permitted keyword prefix without whitespace, as in `validate_notnull` or `var_rate`. The builder checks actual suffixes, argument types and cross-field constraints.
- The model file includes the options reachable from `SqlBuilder`. The application configuration adds the `connection` node. Its driver options appear in the separate options file.

A formula such as `formulaColumn(name="gross", sql_formula="$net + $tax")` has a single string value for the formula. Its contents follow the [expression grammar](expressions.md). Resolving names and checking relation targets requires a model.

## Read options.ebnf

Start at `options`. The leading owner identifies the context of a call. In a model tree that context comes from the parent, so only the `options()` block appears.

```text
db.options() { embeddingProfile(name="text", model="example", dimensions=768) }
connection.options() { driver(connect_timeout=5) }
package.options() { requires(packages="accounts") }
table.options() { numbering(field="code") attachments() }
```

| Owner | Example | Reason |
| --- | --- | --- |
| Database | `embeddingProfile` | Several tables can use one profile. |
| Connection | `driver` | Driver settings depend on the selected dialect. |
| Package | `requires` | The dependency applies to the package. |
| Table | `numbering`, `attachments` | Each behavior belongs to a particular table. |

The file lists every built-in option at its allowed level. A table cannot declare a database profile and a database cannot declare table numbering. The `df` declaration can also appear directly under a column. It then requires a source when enabled.

The grammar describes the arguments of `reset(name=...)`. The builder checks whether the named option belongs to that owner. Repeated declarations may merge by identity. For example, two numbering declarations can target different fields. An enabled option may impose further requirements, such as the field and number of days for retention.

## Regenerate and verify

Run `python -m asqueel.grammar_doc` in the Python checkout with Asqueel installed. This regenerates the signature reference and both EBNF files together. It reads the public `SqlBuilder.to_grammar()` JSON export. The builder supplies direct table routes and resolves the wildcard under `options` through `option_levels()`. No database is required.

Run `python scripts/check_model_grammar.py` with the optional Lark parser to check the examples and invalid inputs.

The two files are self-contained apart from value and suffix tokens. Their contents reflect the built-in Python builder. A custom builder can provide additional options. Regenerate its own rules before relying on them for validation.
