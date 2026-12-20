"""PostgreSQL embedding declarations and provider-independent scheduler operations."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
import re
import struct

from .contracts import UnsupportedFeatureError
from .model_source import options


def _identifier(name):
    if not isinstance(name, str) or not re.fullmatch('[a-z_][a-z0-9_]{0,62}', name):
        raise ValueError(f'Invalid embedding identifier: {name!r}')
    return name


def _profile(attrs):
    name = _identifier(attrs['name'])
    model, size = attrs['model'], attrs['dimensions']
    if not model.strip() or type(size) is not int or not 1 <= size <= 16000:
        raise ValueError(f'{name}: expected a model and dimensions from 1 to 16000')
    version = attrs.get('version', '')
    signature = json.dumps([name, model, version, size]).encode()
    return dict(emb_type=name, model=model, dimensions=size, version=version,
                signature=hashlib.sha256(signature).hexdigest())


def _vector_index(indexed, dimensions):
    """Translate the field shorthand to a PostgreSQL index with cosine distance."""
    if indexed is False:
        return None
    if indexed is not True and not isinstance(indexed, Mapping):
        raise ValueError('embedding indexed expects a boolean or a dictionary')
    if dimensions > 2000:
        raise ValueError('pgvector indexes on vector support at most 2000 dimensions')
    options = {} if indexed is True else dict(indexed)
    method = options.pop('method', 'hnsw')
    if method == 'hnsw':
        bounds = {'with_m': (2, 100), 'with_ef_construction': (4, 1000)}
    elif method == 'ivfflat':
        bounds = {'with_lists': (1, 32768)}
    else:
        raise ValueError('embedding index method must be hnsw or ivfflat')
    for key, value in options.items():
        if key not in bounds:
            raise ValueError(f'Unsupported {method} embedding index option {key!r}')
        low, high = bounds[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'{key} must be an integer from {low} to {high}')
    if method == 'hnsw' and options.get('with_ef_construction', 64) < 2 * options.get('with_m', 16):
        raise ValueError('with_ef_construction must be at least twice with_m')
    return method, {k[5:]: str(v) for k, v in options.items()}


def expand_embeddings(database, expansions):
    profiles = {opt.attributes['name']: _profile(opt.attributes)
                for opt in options(database).values() if opt.name == 'embeddingProfile'}
    declarations = [(owner, opt.attributes) for owner in expansions.values()
                    for opt in options(owner.table).values() if opt.name == 'embedding']
    if not (profiles or declarations):
        return
    if (database.get_attr('implementation') or '').partition(':')[0] not in ('postgres', 'postgres3'):
        raise UnsupportedFeatureError('embedding requires PostgreSQL')
    if declarations and database.value.get_node("extensions.vector") is None:
        database.extensions().extension('vector')
    for owner, attrs in declarations:
        field = _identifier(attrs['field'])
        key = attrs.get('emb_type', 'text')
        if key not in profiles:
            raise ValueError(f'{owner.key}.{field}: missing embeddingProfile {key!r}')
        profile = profiles[key]
        source = owner.node(field)
        if (source is None or source.node_tag != 'column' or source.get_attr('encrypted')
                or source.get_attr('dtype') not in (None, 'T', 'A', 'C')
                or source.get_attr('sql_generatedExpression') or source.get_attr('sql_pg_generatedExpression')):
            raise ValueError(f'{owner.key}.{field}: embedding requires an unencrypted physical text field')
        pk = owner.table.get_attr('pkey')
        if not pk or owner.node(pk) is None or owner.node(pk).node_tag != 'column':
            raise ValueError(f'{owner.key}: embedding requires a single physical primary key')
        _identifier(pk)
        name = _identifier(source.get_attr('sqlname') or field)
        vector = field + '_emb'
        _identifier(vector + '_stale')
        owner.table.attr.setdefault('embedding_fields', {})[field] = profile
        owner.add(field + '_hash', 'T', position='last', required={'sql_generatedExpression': f'md5("{name}"::text)'})
        owner.add(vector, 'VEC', position=f'after:{field}_hash', required={'size': str(profile['dimensions'])})
        index = _vector_index(attrs.get('indexed', False), profile['dimensions'])
        if index:
            method, storage = index
            owner.table.index(columns=vector, method=method, opclasses={vector: 'vector_cosine_ops'},
                              with_options=storage or None)
        owner.add(vector + '_hash', 'T', position=f'after:{vector}')
        # Only the source hash is physical. A model change needs no generated-column DDL.
        stamp = f"('{profile['signature']}' || ${field}_hash)"
        owner.formula(vector + '_stale',
                      f"(${field} IS NOT NULL AND ${field} <> '' AND "
                      f"(${vector} IS NULL OR ${vector}_hash IS DISTINCT FROM {stamp}))", position='last', dtype='B')


@dataclass(frozen=True)
class EmbeddingJob:
    table: str
    field: str
    pkey: object
    text: str
    source_hash: str
    previous: str | None
    emb_type: str
    model: str
    version: str
    dimensions: int
    signature: str


def _spec(table, field):
    fields = table.model.attributes.get('embedding_fields', {})
    if field not in fields:
        raise ValueError(f'Undeclared embedding field: {field!r}')
    return fields[field]


def _limit(value):
    if type(value) is not int or value < 1:
        raise ValueError('Expected a positive limit')
    return value


def pending(table, field, limit, after):
    profile = _spec(table, field)
    pk = table.model.pkey
    where = f'${field}_emb_stale'
    bindings = {}
    if after is not None:
        where += f' AND ${pk} > :embedding_after'
        bindings['embedding_after'] = after
    rows = table.query(columns=f'${pk},${field},${field}_hash,${field}_emb_hash',
                       where=where, order_by=f'${pk}', limit=_limit(limit), **bindings).fetch()
    return [EmbeddingJob(table.model.fullname, field, row[pk], row[field], row[field + '_hash'],
                         row[field + '_emb_hash'], **profile) for row in rows]


def _encode(vector, size):
    error = f'Expected a nonzero vector of {size} finite float32 numbers'
    if (not isinstance(vector, (list, tuple)) or len(vector) != size
            or not all(type(v) in (float, int) for v in vector)):
        raise ValueError(error)
    # pgvector stores single precision. Reject overflow and all-zero underflow
    # before opening a write transaction or evaluating a cosine distance.
    try:
        values = struct.unpack(f'!{size}f', struct.pack(f'!{size}f', *vector))
    except (OverflowError, struct.error) as exc:
        raise ValueError(error) from exc
    if not any(values) or not all(map(math.isfinite, values)):
        raise ValueError(error)
    return json.dumps(vector, separators=(',', ':'))


def store(table, job, vector):
    field = job.field
    profile = _spec(table, field)
    if job.table != table.model.fullname or job.signature != profile['signature']:
        return False
    encoded = _encode(vector, profile['dimensions'])
    pk = table.model.pkey
    # Acquire the lock only after the external call. Recheck visibility and the
    # previous stamp under the lock so concurrent or late results cannot win.
    where = (f'${pk}=:job_key AND ${field}_hash=:source_hash AND ${field}=:source_text '
             f'AND ${field}_emb_hash IS NOT DISTINCT FROM :previous AND ${field}_emb_stale')
    locked = table.query(columns=f'${pk}', where=where, for_update=True, job_key=job.pkey,
                         source_hash=job.source_hash, source_text=job.text, previous=job.previous)
    if not locked.fetch():
        return False
    return table.query(where=f'${pk}=:job_key', job_key=job.pkey).sql_update({
        field + '_emb': encoded, field + '_emb_hash': job.signature + job.source_hash}) == 1


def _current(field):
    return f"${field} IS NOT NULL AND ${field} <> '' AND NOT ${field}_emb_stale"


def _distance(field):
    return f'(${field}_emb <=> CAST(:embedding_query AS vector))'


def nearest(table, field, vector, columns, condition, limit, kwargs):
    profile = _spec(table, field)
    encoded = _encode(vector, profile['dimensions'])
    where = _current(field)
    if condition:
        where += f' AND ({condition})'
    distance = _distance(field)
    columns = columns or '$' + field
    if not isinstance(columns, str):
        columns = ', '.join(columns)
    return table.query(columns=f'{columns}, {distance} AS distance', where=where,
                       order_by=f'{distance}, ${table.model.pkey}', limit=_limit(limit),
                       embedding_query=encoded, **kwargs)


def hybrid(table, text, field, vector, mode, columns, condition, language, limit, candidates, kwargs):
    """Build two independent, policy-aware SELECTs or rerank a single text SELECT."""
    if mode not in ('fusion', 'rerank'):
        raise ValueError('Expected fusion or rerank mode')
    if field not in table.model.attributes.get('fts_local', {}):
        raise ValueError('hybridQuery requires a local fullText field')
    _limit(limit)
    if candidates is not None and (mode != 'fusion' or _limit(candidates) < limit):
        raise ValueError('candidates is for fusion and must be at least limit')
    columns = columns or '$' + field
    if not isinstance(columns, str):
        columns = ', '.join(columns)
    common = dict(field=field, condition=condition, language=language, snippet=False)
    if vector is None:
        return table.tsQuery(text, columns=columns, limit=limit, **common, **kwargs)
    if mode == 'rerank':
        encoded = _encode(vector, _spec(table, field)['dimensions'])
        distance = f'CASE WHEN {_current(field)} THEN {_distance(field)} END'
        order = f'{distance} ASC NULLS LAST, #TSRANK DESC, ${table.model.pkey}'
        return table.tsQuery(text, columns=f'{columns}, {distance} AS distance',
                             order_by=order, limit=limit, embedding_query=encoded, **common, **kwargs)
    # Apply pagination only after fusion, preserving the original positions.
    offset = kwargs.pop('offset', 0)
    if type(offset) is not int or offset < 0:
        raise ValueError('Expected a nonnegative offset')
    if candidates is not None and candidates < offset + limit:
        raise ValueError('candidates must cover offset + limit')
    size = candidates or max(50, offset + limit)
    projection = f'{columns}, ${table.model.pkey} AS pkey'
    lexical = table.tsQuery(text, columns=projection, limit=size, **common, **kwargs)
    semantic = table.vectorQuery(field, vector, columns=projection, condition=condition,
                                 limit=size, **kwargs)
    return lexical._combine(semantic, 'RRF').query(
        order_by='$score DESC, $text_position ASC NULLS LAST, $pkey', limit=limit, offset=offset)
