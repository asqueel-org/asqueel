# Write a record cluster

`SqlTable.writeRecordCluster(recordCluster, recordClusterAttr)` writes the
changeset of a form. A changeset holds the changed fields of one record and the
changes of its related records. The method checks concurrent edits, then writes
all records in a fixed order. It translates GenroPy `writeRecordCluster` and
`_splitRecordCluster` (genropy 6fa90fcf52, `gnrsqltable/crud.py`).

```python
from genro_bag import Bag

cluster = Bag()
cluster.set_item("name", "Ada L.", _attributes={"oldValue": "Ada"})
record = db.table("app.customer").writeRecordCluster(
    cluster, {"_pkey": pkey, "lastTS": last_ts})
db.commit()
```

The method never commits. The caller owns the transaction and decides to
commit or roll back. Permissions, RPC, the user interface and the commit policy
stay in the application.

## Changeset format

`recordCluster` is a Bag. `recordClusterAttr` is a dict.

| Item | Meaning |
|---|---|
| Field node `<column>` | The new value. Its `oldValue` attribute is the value the form read. |
| Field attribute `_gnrbag` | The value is a Bag column. The merge check does not compare it. |
| Node `@<relation>` with `mode='O'` | A related-one cluster: a Bag with its own attributes. |
| Node `@<relation>` with `mode='M'` and `one_one` | A reverse one-to-one cluster. |
| Node `@<relation>` with `mode='M'` | A Bag of child clusters, one node for each row. |
| Node `@<relation>_removed` | A Bag of child clusters to delete. |
| `_pkey` | The key of an existing record, typed as `record()` takes it. A composite key is its serialized string. |
| `_newrecord` | The record is new. |
| `_deleterecord` | Delete the record. With `_newrecord`, nothing is written. |
| `lastTS` | The `lastTS` value the form read, as a string. |

Every child cluster uses the same attributes, recursively.
A relation node with the value `None` carries no change and is ignored.
A relation node without `mode` takes the mode of the model relation.
A node whose mode contradicts the model relation raises `ValueError`.
The method removes the relation nodes from `recordCluster`, as the legacy does.

## Write order

1. Remove the relation nodes from the changeset.
2. For an existing record, read the row again with the dialect row lock.
3. Check concurrent edits (see below).
4. For a delete, run the table `delete()`, with its cascades, and return `None`.
5. Write each related-one cluster. Copy its key into the main record.
   Write its `lastTS` into `recordClusterAttr['lastTS_<relation>']`.
6. Insert the new record, or update the existing record when its fields changed.
7. Write each reverse one-to-one and related-many cluster.
   A new child receives the key of the main record.
   Children with `_deleterecord` are deleted.

Each step calls the ordinary `insert`, `update` and `delete` commands.
Triggers, counters, generated keys, defaults, constraints and cascades run as
for single-record writes. Composite relation keys copy each physical member.
The method returns the written record as a dict, with generated keys and
`lastTS`, or `None` after a delete.

## Concurrent edits

For an existing record with changed fields or a delete:

- `changed_TS` is true when `lastTS` is present and differs from the stored value.
- A changed `lastTS` refuses the save when the table has `noChangeMerge`.
- A changed `lastTS` always refuses a delete.
- Without `noTestForMerge`, the fields are compared when `lastTS` changed or is missing.
  A field conflicts when its new value differs from the stored value and its
  `oldValue` also differs from the stored value. A conflict refuses the save.
- An unchanged `lastTS` skips the field comparison.
- A record that another user deleted refuses the save.

The refusals raise `SaveException`. Its `msgargs` contain `fldname`, `oldValue`
and `newValue` for a field conflict. The message names the field and the two values.

Declare the policies on the table model, for example
`pkg.table('customer', noChangeMerge=True)`. The optional `invalidFields`
table attribute names a physical column for the JSON validation report
from `_invalidFields`. Corrections clear that column. The cluster attributes
`__old` and `_newrecord` are stripped from persisted XML without changing
the submitted Bag.

The package attribute `noTestForMerge`, from `Package.config_attributes()`,
also disables the field comparison for every table of the package.

Passing `old_record` to `update()` does not detect a stale value.
Use `writeRecordCluster` for optimistic concurrency.

## Transaction

The whole cluster runs in one write operation of the caller transaction.
A hook that calls `commit()` during the cluster raises `TransactionStateError`.
Any error, from SQL or from Python, makes the connection rollback-only.
After an error, call `rollback()`: no record of the cluster stays written.

## Read-only relations

A virtual relation is read-only. A cluster node for a virtual relation raises
`UnsupportedFeatureError`. A label that is not a model relation raises `ValueError`.

## Differences from GenroPy

- When only a related-one node changes the parent foreign key, the parent
  is updated even if no scalar changes were sent.
- Optional `debugPath` writes XML dumps of the scalar and related changes to a trusted local directory. Relation names are checked against the model before writing.
- The return value is a dict, not a Bag.
- `lastTS` values are compared as strings on both sides.
- A `lastTS` for a table without a `lastTS` column raises `ValueError`.
- A record that another user deleted raises `SaveException`, not a missing-record error.
- A related-one cluster with `_deleterecord` raises `UnsupportedFeatureError`.
  The legacy fails with a `TypeError` in this case.
- Store routing (`storename`, `storefield`) is not available, as for every write.
