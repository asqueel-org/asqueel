# Full-text search on PostgreSQL

Use a local index to return records from one table. Use the shared document
catalog to search across packages. Either works independently. Both use
PostgreSQL text search configurations, `tsvector` and GIN.

## Declare the fields

Given a PostgreSQL database recipe `root` and tables with a single primary key
`id`, the following declarations cover issues and their attachments.

```python
root.options().fullTextCatalog(language='italian')

# app.issue has text columns title and body.
opts = issue.options()
opts.fullText('title')
opts.fullText('body', mode='document', name='{title}', document_type='issue')

# gh.attachment.issue_id is a direct relation to app.issue.id.
attachment.options().fullText('text', mode='document', maintable_pkey='issue_id')
```

Local search alone needs no catalog. The default configuration is `simple`.
Each field can override it with `language='english'`, for example. Use a
single configuration per field. Encrypted columns cannot be indexed.
Use `fullTextCatalog(table='ltx.document')` to choose another catalog name.
Use the same catalog across participating packages.

Run `shared.migration_plan()` to review the SQL, then `shared.migrate()`.
The local declaration adds a stored generated column `title_tsv` with a
GIN index. Changing the generated expression later requires an explicit
schema migration. The document mode creates row triggers and backfills
existing rows in the PostgreSQL DDL transaction. The exported migration JSON includes the
PostgreSQL functions, triggers and their initial population SQL. It can also
be applied directly with the migration engine. Document mode requires
`asqueel-migration>=0.5.0`, included in the `migration` and `dev` extras.
Install `asqueel[postgresql,migration]` to use it. Large tables
can take time to backfill and lock during deployment.

## Query

```python
with shared.open() as db:
    issues = db.table('app.issue')
    hits = issues.tsQuery('ricerca', field='title').fetch()
    docs = db.table('_asql_.document')
    results = docs.tsQuery(
        'ricerca -bozza', columns='$name,$source_column,$document_type',
        condition='$app_issue_id=:issue', issue=7,
    ).fetch()
```

The catalog query returns the issue and its attachments when their text
matches. The additional columns are `rank` and `document_snippet`
(`snippet` for local search). Use `snippet=False` to avoid computing
headlines, or `rank=False` to omit the score and default sorting. Specify
`field` when several local fields are indexed. Catalog searches filter by
the requested configuration, defaulting to the catalog language. Sanitize
headlines before displaying them as HTML because they include source text.

For custom projections use a query-local channel. The search string and
configuration are bound parameters.

```python
hits = issues.query(
    columns='$id,#TSRANK_title AS score,#TSHEADLINE_title($title) AS excerpt',
    where='#TSQUERY_title($title_tsv,:term,:lang)',
    term='ricerca', lang='italian', order_by='#TSRANK_title DESC',
).fetch()
```

The default channel uses `#TSQUERY`, `#TSRANK` and `#TSHEADLINE` without
suffixes. It also supplies the generated `$title_rank` and `$title_snippet`
formulas. Pass four weights and a normalization flag with
`#TSRANK([0.1,0.2,0.4,1.0],8)`. The predicate uses
`websearch_to_tsquery`. An omitted language in the raw macro means `simple`.

## Catalog lifecycle

Each row identifies its source via `source_fkey`, the corresponding physical
key (such as `gh_attachment_id`), `source_column` and `document_language`.
A partial unique index per source prevents duplicate documents. A second
key can link an attachment to its issue. Both tables expose the reverse
relation `ltx_documents`. The trigger copies the current parent, including
changes from or to NULL. With ON DELETE SET NULL on the attachment, deleting
the issue preserves the attachment document. Deferred checks allow the
context key to change within the transaction. Updates via SQL also refresh
the index. Setting the indexed field to NULL removes its document.

Use the catalog as a derived table. Source writers need permission to
maintain its rows and use its sequence. Asqueel root queries on the catalog
apply draft, logical deletion and partition filters for linked records.
Raw SQL needs its own access controls. The reserved prefix `_asql_fts_` scopes the generated functions
and triggers. To stop synchronization after removing the last document field
of a source, keep the catalog declared and review
`shared.migration_plan(allow_removals=True)`. The default plan retains the
old trigger and warns. Apply `shared.migrate(allow_removals=True)` only after
reviewing **all** proposed removals, including unrelated columns and tables.
Retire sources before dropping the catalog. Review archived rows separately.

With `preprocess='ocr'` the source holds a file reference. An external
worker supplies `document_text` and `extraction_ts` on the catalog row.
Check the observed `document_hash` in the worker's UPDATE predicate so a
late result cannot overwrite a newer input. Changing the reference clears
the previous extraction. A file replaced at the same path requires explicit
invalidation by the application. Asqueel does not read files or run OCR.
