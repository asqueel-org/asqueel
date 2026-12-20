"""Dedicated attachment links, shared file identities and storage-independent trash."""
from __future__ import annotations

from datetime import datetime
from inspect import iscoroutine, iscoroutinefunction

from .contracts import UnsupportedFeatureError

REGISTRY = '_asql_.attachment_file'


def declare_attachments(database, tables):
    from .model_source import options
    links = {}
    packages = database.value.get_node('packages') if database.value else None
    for (pkg, name), entry in tables.items():
        spec = options(entry['node']).get('attachments')
        if not spec or not spec.enabled:
            continue
        if (database.get_attr('implementation') or '').partition(':')[0] not in ('postgres', 'postgres3'):
            raise UnsupportedFeatureError('attachments requires PostgreSQL')
        child = name + '_atc'
        key = f'{pkg}.{child}'
        if (pkg, child) in tables:
            table = tables[pkg, child]['node']
            if table.get_attr('pkey') not in (None, 'id'):
                raise ValueError(f'{key}: attachments requires primary key id')
        else:
            table = packages.value.get_node(pkg).table(child, pkey='id')
        opts = options(table)
        if 'attachments' in opts and opts['attachments'].enabled:
            raise ValueError(f'{key}: recursive attachments')
        if 'sysFields' not in opts:
            table.options().sysFields()
        elif not opts['sysFields'].enabled or opts['sysFields'].attributes.get('id') is False:
            raise ValueError(f'{key}: attachments needs sysFields with id')
        if 'counter' not in opts:
            table.options().counter('maintable_id')
        elif not opts['counter'].enabled or opts['counter'].attributes.get('scope') != 'maintable_id':
            raise ValueError(f'{key}: expected a counter scoped to maintable_id')
        elif opts['counter'].attributes.get('field', '_row_count') != '_row_count':
            raise ValueError(f'{key}: attachments requires the _row_count counter')
        table.attr.update(atc_link=True)
        entry['node'].attr.update(atc_attachmenttable=key)
        links[key] = (f'{pkg}.{name}', spec.attributes)
    if not links:
        return links
    internal = packages.value.get_node('_asql_')
    if internal is None:
        internal = packages.package('_asql_', sqlschema='_asql_', sqlprefix=False)
    if internal.get_attr('sqlschema') != '_asql_' or internal.get_attr('sqlprefix') is not False:
        raise ValueError('attachments requires the unprefixed _asql_ schema')
    if ('_asql_', 'attachment_file') in tables:
        raise ValueError(f'attachments reserves {REGISTRY}')
    files = internal.table('attachment_file', pkey='id')
    files.options().sysFields(ldel=False)
    files.column('filepath', dtype='T', unique=True, unmodifiable=True)
    files.column('external_url', dtype='T', unmodifiable=True)
    for field in ('filepath_original_name', 'filepath_hash', 'mimetype', 'text_content'):
        files.column(field, dtype='T')
    files.column('size', dtype='L')
    files.column('info', dtype='X')
    files.column('is_foreign_document', dtype='B', notnull=True, unmodifiable=True, sql_default='true')
    files.column('ref_count', dtype='L', notnull=True, readOnly=True, sql_default='0')
    files.column('orphan_since', dtype='DHZ', readOnly=True, indexed=True)
    files.column('deleting', dtype='B', notnull=True, readOnly=True, sql_default='false')
    files.column('last_attempt', dtype='DHZ', readOnly=True)
    return links


def expand_attachments(expansions, links):
    for key, (parent, attrs) in links.items():
        source, child = expansions[parent], expansions[key]
        pk = source.table.get_attr('pkey')
        node = source.node(pk) if pk else None
        if node is None or node.node_tag != 'column':
            raise ValueError(f'{parent}: attachments requires a single physical primary key')
        dtype = node.get_attr('dtype') or ('A' if node.get_attr('size') else 'T')
        dtype = {'serial': 'L', 'serial4': 'I'}.get(dtype, dtype)
        required = dict(notnull=True)
        if node.get_attr('size'):
            required['size'] = node.get_attr('size')
        child.table_default(caption_field='description', rowcaption='$description')
        master = child.add('maintable_id', dtype, position='first', required=required)
        child.relation(master, f'{parent}.{pk}', relation_name='atc_attachments', onDuplicate=False,
                       onDelete_sql='cascade', onUpdate_sql='cascade', onDelete='cascade', deferred=True)
        file_id = child.add('file_id', 'A', position='first', required=dict(size='22', notnull=True, sqlname='file_id'))
        child.relation(file_id, REGISTRY + '.id', relation_name=key.replace('.', '_') + '_links',
                       onDelete_sql='restrict', onUpdate_sql='restrict', deferred=False)
        # A predeclared relation may have inherited foreign_key=False.
        for column in (master, file_id):
            relation = next(n for n in column.value if n.node_tag == 'relation')
            relation.attr.update(foreign_key=True)
        child.add('description', position='first')
        child.add('info', 'X', position='first')
        if attrs.get('types'):
            child.add('atc_type', position='first', values=attrs['types'])
        if attrs.get('download'):
            child.add('atc_download', 'B', position='first')
        child.table.index(columns='maintable_id,file_id', unique=True)


class AttachmentMixin:
    """Attachment commands on the owner table."""

    def attachmentTable(self):
        key = self.model.attributes.get('atc_attachmenttable')
        if not key:
            raise ValueError(f'{self.fullname} has no attachments')
        return self.db.table(key)

    def _attachment_owner(self, key):
        where, params = self._key_selector(key)
        pk = self.model.pkey
        rows = self.query(columns='$' + pk, where=where, sqlparams=params).fetch()
        if not rows:
            raise ValueError(f'Unknown attachment owner in {self.fullname}')
        return rows[0][pk]

    def addAttachment(self, maintable_id, *, file_id=None, filepath=None, external_url=None,
                      is_foreign_document=False, file_metadata=None, **fields):
        """Register or reuse a file and return the new link, without committing."""
        links = self.attachmentTable()
        if sum(v is not None for v in (file_id, filepath, external_url)) != 1:
            raise ValueError('Supply exactly one of file_id, filepath or external_url')
        if file_id is not None and (is_foreign_document or file_metadata):
            raise ValueError('Cannot change file metadata when sharing an attachment')
        metadata = dict(file_metadata or {})
        allowed = {'filepath_original_name', 'filepath_hash', 'mimetype', 'text_content', 'size', 'info'}
        if metadata.keys() - allowed:
            raise ValueError('Invalid file metadata')
        owner = self._attachment_owner(maintable_id)
        with self.db._write_operation():
            if file_id is None:
                record = self.db.table(REGISTRY).insert(dict(
                    metadata, filepath=filepath, external_url=external_url,
                    is_foreign_document=external_url is not None or is_foreign_document))
                file_id = record['id']
            return links.insert(dict(fields, maintable_id=owner, file_id=file_id))

    def listAttachments(self, maintable_id):
        """Visible links in local order, with the shared file location."""
        links = self.attachmentTable()
        owner = self._attachment_owner(maintable_id)
        return links.query(columns='*,@file_id.filepath AS filepath,@file_id.external_url AS external_url',
                           where='$maintable_id=:owner', owner=owner, order_by='$_row_count').fetch()


_ELIGIBLE = """ref_count = 0 AND orphan_since IS NOT NULL AND NOT is_foreign_document
               AND (orphan_since <= :cutoff OR deleting)"""


def _rows(db, sql, **params):
    cursor = db.execute(sql, params)
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def empty_trash(shared, remove, before, limit, target):
    """Claim durably before I/O. A failed unlink remains sealed for idempotent retry."""
    if not isinstance(before, datetime) or before.utcoffset() is None:
        raise ValueError('before must be a timezone-aware datetime')
    if not callable(remove) or iscoroutinefunction(remove) or type(limit) is not int or limit < 1:
        raise ValueError('Expected a removal callback and a positive integer limit')
    shared.table(REGISTRY)
    result = {'removed': [], 'failed': {}}
    with shared.open(target=target) as db:
        candidates = _rows(db, f"""SELECT id FROM {REGISTRY} WHERE {_ELIGIBLE}
            ORDER BY last_attempt NULLS FIRST, orphan_since, id LIMIT :batch
            FOR UPDATE SKIP LOCKED""", cutoff=before, batch=limit)
        db.commit()
        for candidate in candidates:
            key = candidate['id']
            claimed = _rows(db, f"""UPDATE {REGISTRY}
                SET deleting = true, last_attempt = clock_timestamp()
                WHERE id IN (SELECT id FROM {REGISTRY} WHERE id=:key AND {_ELIGIBLE}
                             FOR UPDATE SKIP LOCKED) RETURNING id""", key=key, cutoff=before)
            db.commit()
            if not claimed:
                continue
            # The uncommitted DELETE checks all restrictive FKs before touching
            # storage and holds the lock against other workers until commit.
            files = _rows(db, f"""DELETE FROM {REGISTRY} WHERE id IN (
                SELECT id FROM {REGISTRY} WHERE id=:key AND deleting AND ref_count=0
                FOR UPDATE SKIP LOCKED) RETURNING filepath""", key=key)
            if not files:
                db.commit()
                continue
            try:
                ack = remove(files[0]['filepath'])
                if iscoroutine(ack):
                    ack.close()
                if ack is not None and ack is not True:
                    raise RuntimeError('Storage refused removal')
            except Exception as exc:
                db.rollback()
                result['failed'][key] = str(exc)
            else:
                db.commit()
                result['removed'].append(key)
    return result
