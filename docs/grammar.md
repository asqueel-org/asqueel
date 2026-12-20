# SQL model grammar reference

Generated from the live grammar by `asqueel.grammar_doc.generate_grammar_md()`. Do not edit by hand: regenerate with `python -m asqueel.grammar_doc`.

See the [model and options EBNF](guide/model-grammar.md) for the structural rules and downloads.

Element signatures are **closed**: an attribute the signature does not declare raises. An element accepts only the attribute families its declaration names (`validate_*`, `var_*`, `select_*`, `col_*`).

## Hierarchy

```
db
├── packages[:1]
├── extensions[:1]
└── options[:1]
```

## Elements

### `db`

Database root, one per model.

- Contains: packages[:1], extensions[:1], options[:1]
- Child addressing: ordered internal labels for packages, extensions, options
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the database name — the JSON `entity_name`. |
| implementation | `str` | `'sqlite'` | physical |  |
| name_long | `str \| None` | `None` | physical |  |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `extensions`

The explicit collection of database extensions.

- Contains: extension
- Child addressing: SQL-name labels for extension
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `extension`

A PostgreSQL extension.

Rendered `CREATE EXTENSION IF NOT EXISTS` and never dropped.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the extension name (`pg_trgm`, `unaccent`, …). |
| name_long | `str \| None` | `None` | physical |  |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `tables`

The explicit collection of a package's tables.

- Contains: table
- Child addressing: SQL-name labels for table
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `table`

A table.

- Contains: columns[:1], virtual_columns[:1], composites[:1], constraints[:1], indexes[:1], options[:1], colgroup, virtualRelation
- Child addressing: ordered internal labels for columns, virtual_columns, composites, constraints, indexes, options, colgroup, virtualRelation
- Projection flags: none declared
- Extra keys: `partition_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the table name — physical, and this node's key. |
| pkey | `str \| None` | `None` | physical | comma-joined physical column names, the JSON `pkeys`. Every name must exist among the table's physical columns. |
| comment | `str \| None` | `None` | physical | free description. |
| caption_field | `str \| None` | `None` | semantic | the column that captions a row. |
| name_long | `str \| None` | `None` | semantic | human label. |
| name_plural | `str \| None` | `None` | semantic | human label, plural form. |
| name_short | `str \| None` | `None` | semantic | short human label. |
| name_full | `str \| None` | `None` | physical |  |
| rowcaption | `str \| None` | `None` | physical |  |
| newrecord_caption | `str \| None` | `None` | physical |  |
| order_by | `str \| None` | `None` | physical |  |
| lookup | `bool` | `False` | physical |  |
| tabletype | `str \| None` | `None` | physical |  |
| sqlname | `str \| None` | `None` | physical |  |
| sqlschema | `str \| None` | `None` | physical |  |
| pkey_columns | `str \| None` | `None` | semantic | legacy comma-separated source fields for a single textual primary key; not SQL primary-key members. |
| pkey_columns_joiner | `str \| None` | `None` | semantic | legacy separator for that textual key. Absent or empty, the legacy uses underscore. Declaration only. |
| deletable | `bool` | `True` | physical | False refuses every delete of the table's records. |
| lastTS | `str \| None` | `None` | physical | the column holding the last modification timestamp. |
| logicalDeletionField | `str \| None` | `None` | physical | the column marking a row as logically deleted; queries exclude those rows. |
| draftField | `str \| None` | `None` | physical | the boolean column marking a draft row; queries exclude drafts. |
| protectionColumn | `str \| None` | `None` | physical | the column whose value protects a row. |

### `columns`

The explicit collection of physical columns.

- Contains: column
- Child addressing: SQL-name labels for column
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `virtual_columns`

The explicit collection of non-physical columns.

- Contains: aliasColumn, formulaColumn, subQueryColumn, pyColumn, bagItemColumn
- Child addressing: SQL-name labels for aliasColumn, formulaColumn, subQueryColumn, pyColumn, bagItemColumn
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `composites`

The explicit collection of composite column owners.

- Contains: compositeColumn
- Child addressing: SQL-name labels for compositeColumn
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `constraints`

The explicit collection of table constraints.

- Contains: constraint
- Child addressing: SQL-name labels for constraint
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `indexes`

The explicit collection of table indexes.

- Contains: index
- Child addressing: SQL-name labels for index
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `column`

A physical column — the only element that projects as a column.

- Contains: relation, df[:1]
- Child addressing: ordered internal labels for relation, df
- Projection flags: `projects_column`, `projects_relation`
- Extra keys: `validate_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the column name — physical, and this node's key. |
| dtype | `DTYPE \| str \| None` | `None` | physical | asqueel normalized type code. Absent, the renderer defaults to `'A'` when `size` is given, else `'T'`. |
| size | `str \| None` | `None` | physical | `'n'` or `'min:max'` character size. |
| encrypted | `str \| None` | `None` | semantic | Genro mode R (reversible), Q (deterministic equality) or X (one-way token hash). True is shorthand for R. |
| notnull | `bool` | `False` | physical | NOT NULL. Pkey members get it from their pkey membership, not from this flag. |
| unique | `bool \| str` | `False` | physical | single-column UNIQUE. A redundant one on a single-column pkey is dropped by the renderer. A string is read as a boolean: `n`, `no`, `f`, `false`, `0` are false. |
| indexed | `bool \| str \| dict` | `False` | physical | sugar — the renderer materializes a real index item (`structure-1.0` has no `indexed` column attribute). A column carrying a relation is always indexed. A string is read as `unique`. A dict carries the index options, as legacy `fill_json_column_index`: `method`, `where`, `tablespace`, `sorting` (comma-separated, one direction per column), `with_<name>` (a `WITH` storage option) and `unique` (without `where` it makes the column unique and creates no index; with `where` a partial unique index). |
| sql_default | `str \| None` | `None` | physical | SQL DEFAULT expression. |
| sql_extra | `str \| None` | `None` | physical | verbatim tail of the column definition. |
| sql_generatedExpression | `str \| None` | `None` | physical | GENERATED ALWAYS AS expression. |
| sql_pg_default | `str \| None` | `None` | physical | `sql_default` on PostgreSQL; wins over it there. |
| sql_pg_extra | `str \| None` | `None` | physical | `sql_extra` on PostgreSQL; wins over it there. |
| sql_pg_generatedExpression | `str \| None` | `None` | physical | `sql_generatedExpression` on PostgreSQL; wins over it there. |
| sql_sqlite_default | `str \| None` | `None` | physical | `sql_default` on SQLite; wins over it there. |
| sql_sqlite_extra | `str \| None` | `None` | physical | `sql_extra` on SQLite; wins over it there. |
| sql_sqlite_generatedExpression | `str \| None` | `None` | physical | `sql_generatedExpression` on SQLite; wins over it there. |
| comment | `str \| None` | `None` | physical | the column comment. |
| name_long | `str \| None` | `None` | semantic | human label. |
| name_short | `str \| None` | `None` | semantic | human label, short form. |
| name_full | `str \| None` | `None` | semantic | human label, full form. |
| format | `str \| None` | `None` | semantic | display format. |
| print_width | `int \| None` | `None` | semantic | print width. |
| group | `str \| None` | `None` | semantic | field-group key. onInserting, onUpdating, onDeleting, onInserted, onUpdated, onDeleted: field triggers: a method name, called as `trigger_<name>(record, fldname=, tblname=)` on the table or on `trigger_table`, or a callable `f(record, fldname)`. They run at every write, in column declaration order. |
| sqlname | `str \| None` | `None` | physical |  |
| default | `object` | `None` | physical |  |
| default_from | `str \| None` | `None` | physical |  |
| sql_value | `str \| None` | `None` | physical |  |
| readOnly | `bool` | `False` | physical |  |
| unmodifiable | `bool` | `False` | physical |  |
| onInserting | `object` | `None` | physical |  |
| onUpdating | `object` | `None` | physical |  |
| onDeleting | `object` | `None` | physical |  |
| onInserted | `object` | `None` | physical |  |
| onUpdated | `object` | `None` | physical |  |
| onDeleted | `object` | `None` | physical |  |
| trigger_table | `str \| None` | `None` | physical |  |

### `aliasColumn`

A virtual column projecting a related column. Never physical.

An alias inherits the target column's relation as a weak relation during
model rendering, unless it declares an explicit relation of its own.

- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the alias name. |
| relation_path | `str` | *required* | physical | `@relation.column` path to the source column. |
| dtype | `str \| None` | `None` | physical |  |
| name_long | `str \| None` | `None` | semantic | human label. |
| group | `str \| None` | `None` | semantic | field-group key. |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |
| static | `bool` | `False` | semantic | retain the legacy static declaration without executing it. |

### `formulaColumn`

A virtual column defined by SQL. Never physical.

- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: none declared
- Extra keys: `var_*`, `select_*`, `exists_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the column name. |
| sql_formula | `str \| bool \| None` | `None` | physical | an expression over the row's own columns. |
| static | `bool` | `False` | physical |  |
| select | `dict \| str \| None` | `None` | physical | a scalar sub-select. |
| exists | `dict \| str \| None` | `None` | physical | an EXISTS predicate. |
| dtype | `str \| None` | `None` | physical | the resulting type code; `A` when omitted. |
| name_long | `str \| None` | `None` | semantic | human label. |
| group | `str \| None` | `None` | semantic | field-group key. |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `subQueryColumn`

A virtual column defined by a sub-query. Never physical.

- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: none declared
- Extra keys: `var_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the column name. |
| query | `str \| dict \| None` | `None` | physical | the sub-query declaration; may be supplied by a later contribution. |
| aggr | `str \| None` | `None` | physical | one call of the `.aggregate()` grammar (count, sum, avg, min, max, join, to_json, to_xml); it replaces the query columns. |
| mode | `str \| None` | `None` | physical | None, `json` or `xml`, as legacy; not together with `aggr`. |
| dtype | `str \| None` | `None` | physical | the declared result type. |
| name_long | `str \| None` | `None` | semantic | human label. |
| group | `str \| None` | `None` | semantic | field-group key. |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `pyColumn`

A virtual column computed in Python. Never physical.

- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the column name. |
| py_method | `str \| None` | `None` | physical | the method computing it; defaults to `pyColumn_<name>` on the table class. |
| method | `str \| None` | `None` | physical |  |
| required_columns | `str \| tuple \| list \| None` | `None` | physical |  |
| static | `bool` | `False` | physical |  |
| dtype | `str \| None` | `None` | physical | the resulting type code. |
| name_long | `str \| None` | `None` | semantic | human label. |
| group | `str \| None` | `None` | semantic | field-group key. |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `compositeColumn`

N physical columns packed as one navigable key.

Not a column of its own — it projects no column, only what its
members already are. THE mechanism for a multi-column key: a
composite FK is a `relation` on a compositeColumn, and a
composite UNIQUE is `unique=True` here.

- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: `projects_relation`
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the composite name. |
| columns | `str` | *required* | physical | comma-joined member names, all physical columns of the same table. |
| unique | `bool` | `False` | physical | projects a multi-column UNIQUE constraint. |
| name_long | `str \| None` | `None` | semantic | human label. |
| group | `str \| None` | `None` | semantic | field-group key. |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `constraint`

A table constraint.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical | the constraint name — this node's key. |
| constraint_type | `CONSTRAINT_TYPE` | *required* | physical | `'UNIQUE'` (needs `columns`) or `'CHECK'` (needs `check_clause`). |
| columns | `str \| None` | `None` | physical | comma-joined physical column names. |
| check_clause | `str \| None` | `None` | physical | the CHECK expression. |

### `index`

A table index.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| columns | `object \| None` | `None` | physical | comma-joined names, a list or tuple of names, or a `{name: None \| 'DESC'}` dict when per-column ordering matters. |
| name | `str \| None` | `None` | physical | the index name; `<table>_<columns joined by _>_key` when absent. |
| unique | `bool \| None` | `None` | physical | a UNIQUE index. |
| method | `str \| None` | `None` | physical | access method (`btree`, `gin`, …). |
| where | `str \| None` | `None` | physical | partial-index predicate. |
| tablespace | `str \| None` | `None` | physical | target tablespace. |
| with_options | `dict \| None` | `None` | physical | storage parameters. |
| opclasses | `dict \| None` | `None` | physical | PostgreSQL operator class per logical index key. |

### `relation`

A relation on a column. Navigable by default, physical on demand.

At most one per local structural key: the grammar accepts the insertion
so the whole document can be built, and `SqlBuilder.validate_model`
reports every conflicting relation together.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| related_column | `str` | *required* | physical | the target, `package.table.column` or `package.table` (target columns default to the target pkey). |
| foreign_key | `bool` | `False` | physical | emit a physical FK. Only these relations project a foreign key into the migration JSON; every relation on a physical column indexes it. |
| onDelete | `str \| None` | `None` | semantic | Python action on delete of the target row: `raise`, `cascade`, `setnull`, `ignore`, optionally followed by `:message`. |
| onUpdate | `str \| None` | `None` | semantic | Python action on update, same values. |
| onDelete_sql | `str \| None` | `None` | physical | SQL action of the foreign key on delete: `cascade`, `restrict`, `no action`, `setnull`, `setdefault` (any case; `set null`/`set default` too), or the legacy abbreviations `C`, `R`, `N`, `SN`, `SD`. |
| onUpdate_sql | `str \| None` | `None` | physical | SQL action of the foreign key on update, same values; when absent, the default of the backend adapter: `cascade`, no action on DuckDB. |
| deferred | `bool` | `False` | physical | DEFERRABLE INITIALLY DEFERRED. True by default when `onDelete` or `onDelete_sql` is `setnull`. |
| deferrable | `bool` | `False` | physical | make the foreign key DEFERRABLE. Without `initially_deferred` it is initially immediate. |
| initially_deferred | `bool` | `False` | physical | start a deferrable foreign key deferred. |
| indexed | `bool` | `True` | physical | the index of the relation columns, with or without a foreign key. On by default, as legacy; `False` states that the columns are deliberately left unindexed. |
| one_name | `str \| None` | `None` | semantic | human label of the one side. |
| many_name | `str \| None` | `None` | semantic | human label of the many side. |
| one_one | `bool \| Literal['*']` | `False` | semantic | the relation is 1:1. `'*'` without `relation_name` names the inverse after the many table and makes it public. |
| insensitive | `bool` | `False` | semantic | join case-insensitively. |
| name | `str \| None` | `None` | physical |  |
| relation_name | `str \| None` | `None` | semantic | name of the inverse relation on the target (`@<relation_name>`). |
| onDuplicate | `str \| bool \| None` | `None` | physical |  |
| constraint_name | `str \| None` | `None` | physical |  |
| one_group | `str \| None` | `None` | physical |  |
| many_group | `str \| None` | `None` | physical |  |
| many_order_by | `str \| None` | `None` | physical |  |
| eager_one | `bool \| None` | `None` | physical |  |
| eager_many | `bool \| None` | `None` | physical |  |
| external_relation | `bool \| None` | `None` | physical |  |
| resolver_kwargs | `dict \| None` | `None` | physical |  |
| join_on | `str \| None` | `None` | semantic | the ON condition in place of the key equality. Wins over `cnd`. |
| cnd | `str \| None` | `None` | semantic | the ON condition in place of the key equality. The relation projects no foreign key. |
| between | `str \| None` | `None` | semantic | `'value;low;high'`, a range condition in place of the key equality. |
| storefield | `str \| bool \| None` | `None` | semantic | local field carrying the related store name for record resolvers. False explicitly selects the root store. |
| storename | `str \| None` | `None` | semantic | fixed store for this relation. Record resolvers reject unavailable stores before reading. |

### `colgroup`

Ordered group handle; col_* defaults apply to declarations made through it.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: `col_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical |  |
| name_long | `str \| None` | `None` | physical |  |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `packages`

Logical packages; distinct from physical schemas.

- Contains: package
- Child addressing: SQL-name labels for package
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| path | `str \| None` | `None` | physical | folder whose subfolders are packages in the legacy layout; each subfolder declares the package named after it, with that subfolder as its `path`. |

### `package`

Logical table namespace with an explicit physical placement.

- Contains: tables[:1], options[:1]
- Child addressing: ordered internal labels for tables, options
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | semantic | package identifier. |
| sqlschema | `str \| None` | `None` | physical | physical schema name, inferred without a schema declaration; None selects the dialect default. Packages can share a schema. |
| sqlprefix | `bool \| SQL_PREFIX` | `True` | physical | True uses the package name, False omits the prefix. |
| name_long | `str \| None` | `None` | semantic | human label. |
| name_short | `str \| None` | `None` | semantic | short label. |
| name_full | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | semantic | package description. |
| path | `str \| None` | `None` | physical | folder in the legacy layout (`main.py` with class `Package`, `model/<table>.py` with class `Table`) whose tables the package loads. |
| storename | `str \| None` | `None` | semantic | default store for record reads in this package. |

### `options`

Singleton section of typed functions, validated for its owning level.

- Contains: *
- Child addressing: ordered internal labels for *
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `reset`

Remove an accumulated option before subsequent declarations rebuild it.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical |  |

### `driver`

Driver options, checked against the connection's configured dialect.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| connect_timeout | `NON_NEGATIVE_INT \| None` | `None` | physical |  |
| application_name | `str \| None` | `None` | physical |  |
| sslmode | `str \| None` | `None` | physical |  |
| sslrootcert | `str \| None` | `None` | physical |  |
| options | `str \| None` | `None` | physical |  |
| timeout | `NON_NEGATIVE_NUMBER \| None` | `None` | physical |  |
| cached_statements | `NON_NEGATIVE_INT \| None` | `None` | physical |  |
| foreignKeys | `bool \| None` | `None` | physical |  |

### `requires`

Names of packages that must be present when resolving the model.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| packages | `str \| list[str] \| tuple[str, ...]` | *required* | physical |  |

### `type`

Package-local column type and its explicit presentation defaults.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical |  |
| dtype | `DTYPE` | *required* | physical |  |
| size | `str \| None` | `None` | physical |  |
| name_long | `str \| None` | `None` | physical |  |
| name_short | `str \| None` | `None` | physical |  |

### `sysFields`

Describe system fields; expansion happens only during rendering.

syscode opts into __syscode, A size :20, indexed and unique.
It adds no system-record behavior, virtual columns or generated values.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| id | `bool \| dict` | `True` | physical |  |
| ins | `bool \| dict` | `True` | physical |  |
| upd | `bool \| dict` | `True` | physical |  |
| user_ins | `bool \| dict` | `True` | physical |  |
| user_upd | `bool \| dict` | `True` | physical |  |
| ldel | `bool \| dict` | `True` | physical |  |
| draft | `bool \| dict` | `False` | physical |  |
| group | `str` | `'zzz'` | physical |  |
| group_name | `str` | `'System'` | physical |  |
| enabled | `bool` | `True` | physical |  |
| syscode | `bool` | `False` | physical |  |

### `cachedFetch`

Enable cached fetch: expansion adds schema `_asql_` with table `_asql_cached_fetch`.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |

### `fullTextCatalog`

Declare the shared PostgreSQL document table and default text search configuration.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| table | `str` | `'_asql_.document'` | physical |  |
| language | `str` | `'simple'` | physical |  |

### `embeddingProfile`

Declare a PostgreSQL embedding space, shared by tables in any package.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical |  |
| model | `str` | *required* | physical |  |
| dimensions | `int` | *required* | physical |  |
| version | `str` | `''` | physical |  |

### `bagItemColumn`



- Contains: relation
- Child addressing: ordered internal labels for relation
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | physical |  |
| bagcolumn | `str` | *required* | physical |  |
| itempath | `str` | *required* | physical |  |
| dtype | `str \| None` | `None` | physical |  |
| group | `str \| None` | `None` | physical |  |
| name_long | `str \| None` | `None` | physical |  |
| name_short | `str \| None` | `None` | physical |  |
| comment | `str \| None` | `None` | physical |  |

### `virtualRelation`

Declare a filtered collection or an optional related row.

Conditions apply before ordering. Use limit=1 to choose a row, or
one_one=True for a pairing expected to be unique. Reads use the
target primary key to break ties and preserve parents without a match.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: `var_*`

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| name | `str` | *required* | semantic | Relation name without the initial @. |
| relation | `str \| None` | `None` | semantic | Base inverse path or filtered virtual collection. |
| table | `str \| None` | `None` | semantic | Alternative target by full name. Requires a condition. |
| condition | `str \| None` | `None` | semantic | Predicate on target fields. Use :var_name for an owner expression. |
| ask | `dict \| None` | `None` | semantic | Prompt metadata, currently unsupported in compiled reads. |
| name_long | `str \| None` | `None` | semantic | Long display label. |
| name_short | `str \| None` | `None` | semantic | Short display label. |
| comment | `str \| None` | `None` | semantic | Description of the relation. |
| order_by | `str \| None` | `None` | semantic | Target expressions with optional ASC or DESC per term. |
| limit | `int \| None` | `None` | semantic | Positive per-owner bound. 1 exposes an optional row, larger values a collection. |
| one_one | `bool \| None` | `None` | semantic | Declare uniqueness without creating a database constraint. |
| query | `dict \| None` | `None` | semantic | Projected source with columns, optional where, group_by and having. Supply table inside query or inherit it from relation. |

### `hierarchical`

Declare a hierarchy; column entries are names or {name, unique} mappings.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| columns | `str \| list \| tuple \| None` | `None` | semantic |  |
| parent | `str` | `'parent_id'` | semantic |  |
| root_id | `bool` | `False` | semantic |  |
| virtual_roots | `bool` | `False` | semantic |  |
| linked_to | `str \| None` | `None` | semantic |  |
| depth | `POSITIVE_INT \| None` | `None` | semantic |  |
| caption_field | `str \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `counter`

Declare a counter and its scope; no value allocation during construction.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| scope | `str \| list \| tuple \| None` | `None` | semantic |  |
| field | `str` | `'_row_count'` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `relidx`

Declare a relative index; relation required when enabled.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| relation | `str \| None` | `None` | semantic |  |
| field | `str` | `'_relidx'` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `df`

Table option uses templates; column declaration requires source.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| templates | `dict \| str \| None` | `None` | semantic |  |
| source | `str \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `fullUpd`

Declare the timestamp for updates including related content.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| field | `str` | `'__full_mod_ts'` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `sysrecords`

Declare system records or symbolic factories; never insert data at build time.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| records | `dict \| None` | `None` | semantic |  |
| masterfield | `str \| None` | `None` | semantic |  |
| tag | `str` | `'superadmin'` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `release`

Declare version-to-handler references; no transformations run at build time.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| handlers | `dict \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `retention`

Declare retention by field and nonnegative days.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| field | `str \| None` | `None` | semantic |  |
| days | `NON_NEGATIVE_INT \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `broadcast`

Declare change events; no events emitted at build time.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| columns | `str \| list \| tuple \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `archive`

Declare the legacy archivable flag.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| enabled | `bool` | `True` | semantic |  |

### `enabled_when`

Declare a preference condition without evaluating it.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| preference | `str \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `numbering`

Number a text field in a PostgreSQL series. The format determines the period.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| field | `str` | *required* | semantic |  |
| format | `str \| None` | `None` | semantic |  |
| code | `str \| None` | `None` | semantic |  |
| code_field | `str \| None` | `None` | semantic |  |
| date_field | `str \| None` | `None` | semantic |  |
| order_field | `str \| None` | `None` | semantic |  |
| starting_value | `int \| None` | `None` | semantic |  |
| date_tolerant | `bool \| None` | `None` | semantic |  |
| recycle | `bool \| None` | `None` | semantic |  |
| assignIfDraft | `bool \| None` | `None` | semantic |  |
| releaseOnDraft | `bool \| None` | `None` | semantic |  |
| showOnLoad | `bool \| None` | `None` | semantic |  |
| method | `str \| None` | `None` | semantic |  |
| parameters | `dict \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `fullText`

Index a text field locally or contribute it to the shared PostgreSQL document catalog.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| field | `str` | *required* | semantic |  |
| mode | `str` | `'local'` | semantic |  |
| language | `str \| None` | `None` | semantic |  |
| document_type | `str \| None` | `None` | semantic |  |
| name | `str \| None` | `None` | semantic |  |
| preprocess | `bool \| str` | `False` | semantic |  |
| maintable_pkey | `str \| None` | `None` | semantic |  |
| enabled | `bool` | `True` | semantic |  |

### `embedding`

Maintain an embedding for a physical text field using a database profile.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| field | `str` | *required* | semantic |  |
| emb_type | `str` | `'text'` | semantic |  |
| indexed | `bool \| dict` | `False` | semantic | False for exact search, True for HNSW or a dict with method and with_* options. |

### `attachments`

Generate a dedicated attachment table linked to the shared PostgreSQL file registry.

- Contains: *nothing*
- Child addressing: no children
- Projection flags: none declared
- Extra keys: not accepted

| parameter | type | default | plane | description |
| --- | --- | --- | --- | --- |
| types | `str \| None` | `None` | semantic | Optional legacy code:label list for the atc_type field. |
| download | `bool` | `False` | semantic | Include the per-link atc_download flag. |
| enabled | `bool` | `True` | semantic | Set to False to disable this declaration. |
