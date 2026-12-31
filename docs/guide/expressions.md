# Asqueel expression grammar

Read the expressions inside query clauses and model formulas, starting with the Python compiler. Each rule describes how to write an expression. The surrounding clause and the model determine where it can be used.

{download}`Download the EBNF file <expressions.ebnf>`

## Start with a customer

Suppose a customer has a collection called `invoices`. To find customers who have an invoice above a threshold, put this expression in `where`.

```text
@invoices.exists($total > :minimum)
```

The path `@invoices` starts at the customer. Inside `exists`, `$total` belongs to the invoice and `:minimum` is a bound value. A customer with three matching invoices still passes this test once. Selecting `@invoices.total` directly can return three rows for that customer.

| Question | Expression | Result per customer |
| --- | --- | --- |
| Is there a match? | `@invoices.exists($total > :minimum)` | Boolean |
| What is the greatest total? | `@invoices.max($total)` | One value |
| Which invoice has that total? | `@invoices.@max($total).id` | One identifier |
| How many invoices and how much in all? | `@invoices.aggregate(count() AS n, sum($total) AS amount)` | Two columns |

## How to read the rules

The [query grammar](query-grammar.md) defines how these clause strings enter a read and how reads compose.

The file uses W3C-style EBNF. A production starts with `::=`. Quoted text is literal. Adjacency means sequence, `|` separates alternatives, parentheses group terms, and `?`, `*`, `+` mean optional, zero or more, and one or more. Uppercase names are tokens supplied by the lexer. The examples use canonical spelling. Keep sigils and dotted paths together, use lowercase relation operations, uppercase macros and spaces around `AS`.

The entry point is the argument being compiled. A sequence passed to `columns` is joined with commas first. Only top-level commas split items. Use `*` for the whole table. Prefix wildcards such as `*inv` are unsupported. Use a simple explicit alias for a computed measure. A quoted SQL alias does not enable quoted logical field names.

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* Clauses */
:end-before: /* Expressions */
```

## Names and embedded SQL

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* Expressions */
:end-before: /* Collections */
```

| Token | Meaning |
| --- | --- |
| `WORD` | A word of letters, digits or underscores. Use a letter or underscore first for portable names. Resolution depends on the model. |
| `FIELD_NAME` | A complete word at the end of a related column path. A following opening parenthesis, even after whitespace, reserves the name for a relation operation. |
| `QUERY_NAME` | A declared subquery name in a formula. Reserve macro names and their channel suffixes for the macro rules. |
| `DIGITS`, `NUMBER` | Unsigned decimal digits, or an unsigned decimal weight such as `0.4`, respectively. |
| `STRING`, `QUOTED_NAME` | Single-quoted text or double-quoted identifier. Double the matching quote to escape it. A quoted ordering is read as text. |
| `LABEL` | One word between matching single or double quotes. |
| `ENV_KEY` | An environment key or fallback name without a comma or closing parenthesis. |
| `SQL_TOKEN` | One ordinary dialect token, such as a function name, operator, literal or keyword. It excludes Asqueel references, macros, top-level separators and structural clause suffixes. |

The grammar describes Asqueel extensions around SQL. Parse reserved constructs before ordinary tokens. Split aliases, sort directions and options only at their own nesting level. A comma in `COALESCE($total, 0)` belongs to the SQL call. SQL precedence, casts and type checking belong to the dialect. Python currently expands text in stages. These rules describe supported usage, including context restrictions below, rather than every string that passes through to a driver.

- `$name` resolves a local physical or virtual field. `@customer_id.@state_id.name` follows two edges. The final field has no dollar sign.
- In a correlated condition, `#THIS.id` and `#THIS.@customer_id.name` start at the immediate owner. Each nested collection opens a new scope.
- `:env_name` can read an environment value. In a filter, a supplied value that names an existing field or path can be interpreted as a symbolic reference. Keep expression text under application control.
- In a formula, `#amount` can refer to a declared named subquery. A leading hash alone does not register a macro.

## Collections and row selection

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* Collections */
:end-before: /* Projections */
```

A relation operation needs a collection at the last edge. Earlier edges must be to-one. Use nesting for successive collections, for example `@invoices.avg(@lines.sum($amount))`. The operand of a scalar call is one expression without an alias. Use `count()` to count rows and `count($code)` to count non-null values. Use `count(DISTINCT $code)` to count different codes. On an empty collection, count returns zero and the other scalar aggregates return SQL NULL.

The operation after `@(...)` determines how many rows the query uses. For example, `@invoices.@($total > :minimum).sum($total)` sums every invoice above the threshold for each customer. With `@invoices.@(order_by=$date DESC, limit=5).aggregate(sum($total) AS recent)`, the database first selects the five most recent invoices and then sums their totals. An ordering inside `aggregate()` controls the order of the selected values.

A selector needs a result after the closing parenthesis. For example, `@invoices.@($total > :minimum, order_by=$id DESC).code` selects a code. A second selector or a scalar call may follow the selected row. A named virtual relation with a single row can expose a field directly.

- Each selector ordering term must contain a field or related reference. The default is descending for `@max` and ascending for `@min` and `@()`. Missing primary-key terms break ties. NULLs sort last. No match yields NULL.
- The positional condition must come first. Named options occur at most once. When selecting one row, only `limit=1` is allowed. A quoted condition or ordering is unwrapped before compilation.
- Use `@min($date).id` and `@max($date).id` after a relation when migrating from `first($date).id` and `last($date).id`.

## Multi-column projections and pivots

Use `aggregate()` on a collection. Put the ordering of its results inside the call.
When upgrading from an earlier release, replace `.aggr(` with `.aggregate(`.
The model keyword `subQueryColumn(..., aggr=...)` stays the same.

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* Projections */
:end-before: /* Macros */
```

Use `aggregate()` in the projection only. Give it at least one measure. Name the results inside the call. Each measure produces one result. Write the alias after the closing parenthesis, as in `sum($net) AS net, sum($tax) AS tax`. Inside this call, `count()` accepts no argument. A simple bare column in a numeric measure is shorthand for a local field.

```text
@invoices.aggregate(order_by='$id DESC', sum(COALESCE(NULLIF($code, ''), '-'), ',') AS codes)
@invoices.aggregate(count() AS n, pivot=(EXTRACT(YEAR FROM $date), [2022:2026]))
```

The second argument of `sum($code, ',')` is the text separator. The example uses `NULLIF` and `COALESCE` to replace both empty strings and NULL with a dash. Empty `to_json()` and `to_xml()` select all fields. Check adapter support for ordered and structured aggregates.

One optional pivot expands scalar measures only. The example produces `n_2022` through `n_2025`. The end of a range is exclusive. Use an increasing range or a nonempty list of one type. Extracted parts require integers. Generated names must be distinct ignoring case. The expansion is limited to 1,024 columns.

## Macro contexts

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* Macros */
:end-before: /* PostgreSQL */
```

| Form | Where it applies |
| --- | --- |
| `#IN_RANGE($total, :low, :high)` | Inclusive WHERE bounds. A null bound leaves that end open. |
| `#PERIOD($date, :period)` | WHERE on a date field. The period parser uses the locale and work date. |
| `#BAG($details) AS details`, `#BAGCOLS($details)` | Outer projection. Bag conversion or leaf expansion occurs after fetch. |
| `#ENV(region,fallback)` | A formula column's SQL formula. The second key is optional. |
| `#TEMPLATE('${n}', $name AS n)` | Compose text in clauses and formulas. Each placeholder has one named argument. Unused and repeated argument names are errors. Use `$$` for a literal dollar sign. |

Legacy substitution also understands conditional fragments such as `${AND $id=1}` when a symbol map is available. That substitution step is separate from the named placeholders inside a template string.

## PostgreSQL search channels

```{literalinclude} expressions.ebnf
:language: text
:start-after: /* PostgreSQL */
```

Declare a channel in `where`. Read its score or headline in `columns` or `order_by` in the same SELECT. For example, pair `#TSQUERY_a($title_tsv,:q,:lang)` with `#TSRANK_a`. Use a different suffix for a second search of the same kind. The default channel has no suffix. A text search needs a TSV column. A weighted rank takes four weights and an optional normalization integer.

Pair `#VECQUERY($embedding,:target)` with `#VECRANK`. The source must resolve to a VEC column. The target is a vector parameter or another VEC column. The score is one minus cosine distance.

## Check the boundary

| Expression | Why the compiler rejects it |
| --- | --- |
| `@invoices.exists($id, $total)` | Only one predicate is allowed. |
| `@invoices.sum($total, $qty)` | A scalar sum has one operand. |
| `@invoices.@max($total)` | The selected row still needs a result field or operation. |
| `@invoices.aggregate(count($id))` | The projection form counts rows with `count()`. |
| `@invoices.aggregate(count(), pivot=($qty, [3:3]))` | The range is empty. |

The reference follows the Python read compiler. Other language bindings and individual adapters can support a subset. The model builder has a [separate grammar](model-grammar.md) for declarations such as `column`, `formulaColumn` and `virtualRelation`.
