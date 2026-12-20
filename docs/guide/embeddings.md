# Embeddings on PostgreSQL

Install pgvector on the server and use `asqueel[postgresql,migration]`.
The migration role needs permission to create the `vector` extension unless
it is already enabled. Full-text search remains independent.

## Declare a profile and its fields

Use a database profile for each embedding space. The application maps the
profile to an API client and holds its credentials. The model names and
dimensions below are illustrative.

```python
opts = root.options()
opts.embeddingProfile('text', model='example-text', dimensions=1024, version='1')
opts.embeddingProfile('code', model='example-code', dimensions=768, version='1')

fields = skill.options()
fields.embedding('description')
fields.embedding('content', emb_type='code')
fields.fullText('description')  # optional
```

The source needs a single physical primary key and an unencrypted physical
text column. Review `shared.migration_plan()` before running `shared.migrate()`.
PostgreSQL computes `description_hash` for existing rows and subsequent
writes, including SQL outside Asqueel. The other fields are
`description_emb` (vector), `description_emb_hash` (profile signature and
source hash), and the virtual boolean `description_emb_stale`.

## Run a scheduled batch

Schedule this function in the application for each table, field and applicable
partition. The callback receives the job and returns a list of numbers.
Use the same database and partition context for reading and saving.

```python
def run_batch(shared, embed, **env):
    with shared.open(**env) as db:
        jobs = db.table('uke.skill').embeddingJobs('description', limit=50)
        db.commit()

    for job in jobs:
        values = embed(job)
        with shared.open(**env) as db:
            saved = db.table('uke.skill').storeEmbedding(job, values)
            db.commit()
        if not saved:
            continue  # another result won, or the input changed
```

Asqueel makes no network calls. Set timeouts and retry limits in the
application. Failed calculations remain pending. Pass the last job’s primary key as `after` to
continue past failed rows. Restart from the beginning on the next sweep. Avoid overlapping runs to prevent duplicate API
costs. Jobs contain the original text and should stay out of logs.

The save operation locks and rechecks the row after the API call. It rejects
a different profile, a changed source or an already satisfied job. Commit or
abort promptly. Changing the model or version while keeping the dimensions
requeues existing text without DDL. Retire old workers before changing profiles.
For different dimensions, plan a separate data migration. Migration refuses
to resize incompatible nonempty vectors.

## Query current vectors

```python
hits = db.table('uke.skill').vectorQuery(
    'description', query_vector, columns='$id,$description', limit=10
).fetch()
```

Use a nonzero query vector from the same profile. Results include cosine
distance in ascending order, with the primary key breaking ties. Restrict
results with `condition` and ordinary query parameters. Search is exact by default. Stale vectors and rows with NULL or empty
source text are excluded. The previous vector remains physically stored
until replaced or explicitly cleared. Clear it separately when erasing data.

## Optional cosine indexes

Asqueel requires `asqueel-migration>=0.6.1` for the index contract.
Choose one declaration per field. Each example below is an alternative.

```python
opts = skill.options()
opts.embedding('description')  # exact, no vector index
```

```python
opts.embedding('description', indexed=True)  # HNSW defaults
```

```python
opts.embedding('description', indexed=dict(
    method='hnsw', with_m=16, with_ef_construction=64))
```

```python
opts.embedding('description', indexed=dict(method='ivfflat', with_lists=100))
```

The index belongs to the source column `description_emb`. Both methods use
`vector_cosine_ops` to match the distance used by `vectorQuery()` and the
vector branch of fusion. Reranking starts from the text matches. Adding an
index leaves the embedding profile and stored vectors unchanged.

- HNSW can be built on an empty table. Set `with_m` from 2 to 100 and
  `with_ef_construction` from 4 to 1000, at least twice `m`.
- IVFFlat needs representative training data. Populate embeddings first,
  then add the index in a second migration. Set `with_lists` from 1 to 32768.
- Both methods support up to 2000 dimensions on pgvector's `vector` type.
  Larger profiles up to 16000 dimensions can use exact search.

Approximate search can miss neighbors and return fewer results after filtering.
Check recall against an unindexed baseline with representative questions.
Run `ANALYZE` and inspect `EXPLAIN` for the actual query and limit. PostgreSQL
can prefer a sequential scan on a small table. Increasing the fusion candidate
count alone does not increase the index search effort.

Review `migration_plan()` before changing the method or storage parameters.
Index replacement can block writes. To remove an existing index, review the
plan with `allow_removals=True` and check for other pending removals.

For a manually declared physical vector column, the equivalent low-level
model declaration is:

```python
skill.index(columns='description_emb', method='hnsw',
            opclasses={'description_emb': 'vector_cosine_ops'},
            with_options={'m': '16', 'ef_construction': '64'})
```

Operator classes are keyed by logical column name. The renderer maps the
keys to their physical names. Declare the index only once for a given key
sequence. See [pgvector indexing](https://github.com/pgvector/pgvector#indexing).

## Use legacy vector macros

```python
q = skill.query(
    columns='$id, #VECRANK AS similarity',
    where=('#VECQUERY($description_emb, :vec) AND '
           "$description <> '' AND NOT $description_emb_stale"),
    order_by='#VECRANK DESC, $id',
    vec=query_vector,
)
```

As in Genropy, `#VECQUERY` registers a vector pair for this SELECT and checks
only that the first vector is present. Include freshness and text checks when
querying managed embeddings directly. `#VECRANK` returns cosine similarity
(1 minus distance) in a projection, a formula column or the ordering.
The target can be a bound list, tuple, pgvector text value or a second VEC
field. Use matching suffixes for independent pairs, such as `#VECQUERY_a`
and `#VECRANK_a`. Text and vector channels may share the same suffix.

## Combine text and vectors on one source table

Declare local `fullText('description')` and `embedding('description')` on
the same table. Pass the search string and its embedding from the application.

```python
params = dict(field='description', vector=query_vector, columns='$id,$title',
              condition='$status=:state', state='published', limit=10)
fused = skill.hybridQuery('restore backup', **params).fetch()
reranked = skill.hybridQuery('restore backup', mode='rerank', **params).fetch()
```

- **Fusion (default)** runs two limited searches in one PostgreSQL statement.
  Both apply the same visibility rules and condition before selecting candidates.
  The result contains one row per primary key, including text-only and vector-only
  hits. Each channel contributes `1 / (60 + position)` to `score` starting at
  position 1. Ties prefer the better text position, then the primary key.
  The additional columns are `pkey`, `rank`, `distance`, `text_position`,
  `vector_position` and `score`. An absent channel has NULL metrics.
  Reserve those names when selecting custom columns. Use named expressions.
- **Rerank** requires a text match. Sort by increasing cosine distance,
  then decreasing text rank and primary key. Rows without a current vector
  remain eligible after rows with vectors. Returns `rank` and `distance`.
- **No query vector** falls back to local full-text search with `rank` only.
  No API request is made. Neither mode requires the shared document catalog.

Fusion takes `candidates` rows per channel before merging, by default the
larger of 50 and `offset + limit`. Use a fixed candidate count covering all
pages for stable pagination. The limit bounds fusion work. Exact vector
search still computes distances over eligible rows. A text condition that
must hold on every hit belongs in `condition` or in rerank mode.
