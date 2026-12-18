# Attachments on PostgreSQL

Enable attachments on each owner with a single physical primary key. Apply the
model with `shared.migrate()` and foreign keys enabled.

```python
orders.options().attachments(types='PDF:Document,IMG:Image', download=True)
invoices.options().attachments()
```

Each table gets a dedicated sibling such as `sales.orders_atc`. Declare that
table explicitly to add local columns. The link stores `maintable_id`,
`file_id`, `description`, `info` and a per-owner `_row_count`. The two options
above add `atc_type` and `atc_download`. Each owner can link a given file once.
The reverse relation is `@atc_attachments`. The shared file registry is
`_asql_.attachment_file`.

## Share one upload

The application authorizes access to both owners and the file, uploads the
content first and supplies an immutable, globally unique storage key. Never
reuse a key, even after cleanup. Keep upload compensation separate if the
database transaction fails.

```python
with shared.open() as db:
    orders = db.table('sales.orders')
    invoices = db.table('sales.invoices')
    link = orders.addAttachment(order_id, filepath=storage_key, atc_type='PDF',
                                file_metadata={'mimetype': 'application/pdf'})
    invoices.addAttachment(invoice_id, file_id=link['file_id'], description='Order copy')
    orders.attachmentTable().delete(link)
    db.commit()
    files = invoices.listAttachments(invoice_id)
```

The invoice keeps the file. To register an unmanaged object use
`filepath=key, is_foreign_document=True` or `external_url=url`. Both stay
outside automated deletion. File metadata can include `filepath_original_name`,
`filepath_hash`, `size`, `mimetype`, `text_content` and `info`. Replace content
by linking a new identity. Treat paths, file IDs and registry access as trusted
application inputs. The registry spans packages.

## Trash and scheduling

Database triggers count physical links, including direct SQL, cascading
deletes, replacements and truncation. Logical deletion preserves the link.
The last removal sets `orphan_since` within the transaction. A rollback undoes
it. A never-linked upload has no such timestamp. Inspect managed orphans with
`db.attachmentTrash().fetch()`. Link the file again by ID before cleanup to
restore it. Supply the new link metadata yourself.

Schedule the following in the application. This example uses a seven-day
retention period. The library installs no scheduler.

```python
from datetime import datetime, timedelta, timezone

def clean(shared, storage):
    def remove(key):
        storage.delete_if_present(key)

    return shared.emptyAttachmentTrash(
        remove, before=datetime.now(timezone.utc) - timedelta(days=7), limit=100)
```

Call on the shared database, outside the business transaction. Use a synchronous,
idempotent callback limited to the application's managed storage. Return
`None` or `True` only after successful removal or confirmed absence. Raise on
failure. Check `result['removed']` for IDs and `result['failed']` for errors by ID.

A worker locks and rechecks eligibility, commits a deletion marker to block
new links, then checks restrictive foreign keys through an uncommitted delete.
It holds the row lock during storage I/O. Use bounded storage timeouts.
A failed callback rolls back that delete. The marker survives for retry,
even if the retention cutoff changes. Concurrent workers skip locked rows.

Use the cleanup API for managed orphans. Direct deletion of a pending trash
entry is rejected. Restrict administrative access to the registry, including
changes to the deletion marker and destructive DDL.

Before dropping a dedicated table, remove its links with triggers active.
Dropping a table bypasses row triggers. Migrate legacy data explicitly and
verify counts before activating cleanup.
