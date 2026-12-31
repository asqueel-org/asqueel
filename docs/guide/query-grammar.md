# Query and composition grammar

Follow a Python read from a table to a query, combine queries, then select from the result. The grammar covers operations that return a SqlQuery. Fetching rows and counting them are separate steps.

{download}`Download query.ebnf <query.ebnf>`

## Read a composed query

Suppose the amounts for sales 1 through 6 are 100, 120, 50, 75, 10 and NULL. Find the two largest sales above a threshold. The inner query names the result column `amount`. The outer query can sort on that name.

```python
sales = db.table("app.sale")
eligible = sales.query("$id, $amount", where="$amount >= :floor", floor=70)
top = eligible.query("$id, $amount", order_by="$amount DESC, $id", limit=2)
assert top.fetch(row_factory=tuple) == [(2, 120), (1, 100)]
assert top.fetch(floor=110, row_factory=tuple) == [(2, 120)]
```

The first call starts from a table. The second call takes the first query as its source. Overriding `floor` at execution leaves the original default intact. Both queries remain reusable.

The file uses W3C-style EBNF. Start at `query`. Quoted terminals are literal, adjacent terms form a sequence and `|` separates alternatives. Parentheses group terms. The suffixes `?` and `*` mean optional and zero or more. Uppercase names stand for values supplied by the caller or an expression parser.

## Composition

```{literalinclude} query.ebnf
:language: text
:start-after: /* Composition */
:end-before: /* Query calls */
```

`DB_REF`, `TABLE_REF` and `QUERY_REF` refer to an open session, a table and an existing query. A `TABLE_NAME` is a string such as `"app.sale"`. A short table name must be unambiguous. Parenthesize a combined query before calling a method on the whole result.

| Python call | Operator | Rows produced |
| --- | --- | --- |
| `a.union(b)` | `a + b` | UNION removes duplicate rows. |
| `a.unionAll(b)` | <code>a &#124; b</code> | UNION ALL keeps every occurrence. |
| `a.intersect(b)` | `a & b` | INTERSECT keeps distinct rows present on both sides. |
| `a.except_(b)` | `a - b` | EXCEPT keeps distinct rows on the left that are absent on the right. |

Python binds method calls first, followed by `+` and `-` at the same level, then `&`, then `|`. Operators at one level associate left to right. In the example below, grouping changes which rows reach the intersection.

```python
a = sales.query("$id", where={"id": [1, 2]})
b = sales.query("$id", where={"id": [2, 3]})
c = sales.query("$id", where={"id": 3})
first = (a | b & c).query("$id", order_by="$id")
second = ((a | b) & c).query("$id", order_by="$id")
assert first.fetch(row_factory=tuple) == [(1,), (2,), (3,)]
assert second.fetch(row_factory=tuple) == [(3,)]
```

Both operands must use the same session and expose the same number of columns. Columns pair by position. Names come from the left branch. Known types and encryption modes must be compatible. Bag conversions must match. Duplicate elimination compares the complete rows at the operation, before any subsequent projection.

## Query calls and bindings

```{literalinclude} query.ebnf
:language: text
:start-after: /* Query calls */
:end-before: /* Table policies */
```

The first three arguments are `columns`, `where` and `sqlparams`. Positional arguments precede keyword arguments. Supply each argument once. A trailing comma is optional. The notation assumes the values of any unpacked Python arguments are already known.

| Token | Meaning |
| --- | --- |
| `COLUMNS` | A projection string or a sequence of projection strings. Omission selects `*`. |
| `GROUPING_SETS` | List of grouping expressions, one string per set. An empty string requests the grand total. For example, `grouping_sets=["$region, $city", "$region", ""]` produces the same levels as `.rollup("$region, $city")`. Choose only one of `group_by`, `rollup`, `cube` and `grouping_sets` per SELECT. |
| `WHERE`, `GROUP_BY`, `HAVING`, `ORDER_BY` | Strings interpreted by the corresponding rules in the [expression grammar](expressions.md). |
| `FILTER_MAP`, `FILTER_KEY` | A nonempty filter mapping or a string naming a physical column in one. |
| `PARAM_MAP`, `PARAM_KEY` | A parameter mapping or a string key in one. Keys omit the colon. |
| `BIND_NAME`, `VALUE` | An available keyword name and one application value. Reserved options, including unsupported ones and the `jc_` prefix, are excluded from binding names. |
| `UINT`, `POSITIVE` | A nonnegative integer and a strictly positive integer, respectively. |

A table accepts a mapping in `where`. Its conditions combine with AND. A scalar tests equality, a list or tuple tests membership and `None` tests IS NULL. The compiler checks the column and its encryption mode. A derived query accepts a predicate string instead of a mapping.

```python
totals = sales.query(
    "$customer_id, SUM($amount) AS billed",
    group_by="$customer_id", having="SUM($amount) >= :minimum",
    sqlparams={"minimum": 100},
)
report = totals.query("$customer_id, $billed", order_by="$billed DESC")
```

The outer scope sees only named outputs. Keep their names unique and give computed expressions an alias. To navigate a relation, project the original key or foreign key in every relevant branch. A computed value with the same name cannot establish that origin.

Each SELECT has its own bindings. Passing the same name in `sqlparams` and as a keyword in one call is an error. For a public scalar input, an execution override reaches all rebindable occurrences across scopes. Use the original name. A missing required binding differs from an explicit `None`.

## Common table expressions and paging

```python
shared = eligible.cte("eligible_sales")
small = shared.query("$id", where="$amount < :cut", cut=100)
large = shared.query("$id", where="$amount >= :cut", cut=100)
combined = small.unionAll(large).query("$id", order_by="$id")
assert combined.fetch(row_factory=tuple) == [(1,), (2,), (4,)]
assert combined.count() == 3
```

A `CTE_NAME` is an ASCII identifier string starting with a letter or underscore, followed by letters, digits or underscores. The adapter may limit its length. Reuse the same object to share one definition in a statement. Two different definitions cannot share a case-insensitive name or shadow an unqualified model table. Omit `materialized` for the backend default. Explicit Boolean hints are supported on PostgreSQL, SQLite and DuckDB.

An inner order is retained for paging with a nonzero limit or offset. To guarantee final order, set `order_by` on the outer query. A limit of zero omits LIMIT. Apply a limit inside a branch to restrict that branch, or after a set operation to restrict the combined rows.

## Table policies and locks

```{literalinclude} query.ebnf
:language: text
:start-after: /* Table policies */
:end-before: /* PostgreSQL search constructors */
```

Apply row policies at the table. Use only one spelling of each option. `MARK` is the string `"mark"` for logical deletion. `addPkeyColumn=True` adds the primary key to a non-aggregate base projection. The model determines which policies exist.

A base read can request `for_update=True` or a `LOCK_MODE` string, `"NOWAIT"` or `"SKIP LOCKED"`, subject to backend support. Locking conflicts with grouping and distinct reads. Composed reads are read-only and cannot request a row lock.

## PostgreSQL search constructors

```{literalinclude} query.ebnf
:language: text
:start-after: /* PostgreSQL search constructors */
```

`tsQuery` supports local text search or a shared catalog. Its positional slots are query string, language, columns, condition, rank and snippet. A `SEARCH_FIELD` names a configured field. A `VECTOR` is a finite, nonzero vector of the configured dimension. `vectorQuery` supplies its own distance ordering. Its limit must be positive.

`hybridQuery` requires a local text field. The `HYBRID_MODE` string is `"fusion"` by default or `"rerank"`. Without a vector it falls back to text search. Only fusion accepts a candidate count, which must cover the offset plus the limit. Helper-specific arguments and forwarded query options must not collide. For example, a vector search already supplies `order_by`.

## Check the boundary

| Example | What prevents it |
| --- | --- |
| `sales.query(where={})` | An empty mapping would select every row. |
| `eligible.query(where={"id": 1})` | A mapping needs a base table. |
| `eligible.query("$customer_id")` | The inner projection omitted this column. |
| `eligible.cte("bad-name")` | The hyphen is invalid in a CTE name. |
| `a.union("SELECT 1")` | A set operand must be a query. |

The grammar ends at a query object. Inspect `compiled` to see prepared SQL and parameters. Use `fetch()`, `count()` or a cursor to execute a read. Those operations return results and cannot supply another query layer.

Run `python scripts/check_query_grammar.py` from the Python checkout with the optional Lark parser to check the read expressions in this guide. The checker uses a small lexer for the example values. The regression tests execute the same Python examples against SQLite and PostgreSQL.
