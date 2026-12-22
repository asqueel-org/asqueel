"""Table write commands, as GenroPy CrudMixin (fa35e5ad).

Reference gnr/sql/gnrsqltable/crud.py:53-227 and 684-699, record.py:620-632,
utils.py:75-134. The commands return the caller's record, modified in place;
the cycle itself runs in db_write.WriteMixin.

Differences from the legacy, decided in the write-cycle plan:
- ``updateRelated`` continues with the next relation when a key did not
  change (genropy#1686) and refuses with ``save`` (genropy#1687);
- generated UUIDs come from ``genro_toolbox.uid.get_uuid``.

``writeRecordCluster`` and ``_splitRecordCluster`` translate genropy 6fa90fcf52
crud.py:496-677 (asqueel#144). Their differences are listed in
docs/guide/record-cluster.md.
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from genro_bag import Bag
from genro_toolbox.uid import get_uuid

from .common import split_names, sql_attribute_declared
from .contracts import UnsupportedFeatureError
from .write_compiler import toTypedJSON

_INTEGER_DTYPES = frozenset({'L', 'I', 'R'})
_UUID_DTYPES = frozenset({'T', 'A', 'C'})
_FIELD_EVENTS = ('onInserting', 'onUpdating', 'onDeleting', 'onInserted', 'onUpdated', 'onDeleted')


class CrudMixin:
    """insert, update, delete and the related-record actions of a table."""

    # ------------------------------------------------------------------
    #  Commands
    # ------------------------------------------------------------------

    def insert(self, record, **kwargs):
        """Insert a single record and return it, modified by the cycle."""
        self.db.insert(self, record, **kwargs)
        return record

    def update(self, record, old_record=None, pkey=None, **kwargs):
        """Update a single record and return it.

        The key of the WHERE comes from ``old_record``, then ``pkey``, then the
        record; ``old_record`` is never read from the database.
        """
        if old_record and not pkey:
            pkey = old_record.get(self.model.pkey)
        if record.get(self.model.pkey) == pkey:
            pkey = None
        self.db.update(self, record, old_record=old_record, pkey=pkey, **kwargs)
        return record

    def delete(self, record, **kwargs):
        """Delete a single record: a key string, or a dict taken as it is.

        A key string is reread with a lock; a missing one returns without error.
        """
        if isinstance(record, str):
            with self.db._write_operation():
                self._lock_behaviors()
                record = self._reread(record)
            if record is None:
                return
        self.db.delete(self, record, **kwargs)

    def insertOrUpdate(self, record):
        """Insert ``record`` when its key has no row, else update it with that row as old_record."""
        pkey = record.get(self.model.pkey)
        old_record = None
        if pkey not in (None, ''):
            where, sqlparams = self._key_selector(pkey)
            old_record = self.query(where=where, sqlparams=sqlparams,
                                    for_update=True).fetchRecord(ignoreMissing=True)
        if old_record is None:
            return self.insert(record)
        return self.update(record, old_record=dict(old_record))

    def lock(self, mode='ACCESS EXCLUSIVE', nowait=False):
        """Lock the table in the current transaction; on SQLite, take the write reservation."""
        db = self.db
        db.execute(db.write_compiler.lock_table(self.model, db.environment_snapshot(),
                                                mode=mode, nowait=nowait)).close()

    def _reread(self, pkey):
        """The complete row of ``pkey``, locked, outside the draft/logical-delete/partition filters; None if missing."""
        where, sqlparams = self._key_selector(pkey)
        columns = ','.join('$' + name for name in self.model.columns)
        row = self.query(columns=columns, where=where, sqlparams=sqlparams, for_update=True,
                         exclude_draft=False, exclude_logical_deleted=False, ignore_partition=True,
                         bagFields=True).fetchRecord(ignoreMissing=True)
        return None if row is None else dict(row)

    # ------------------------------------------------------------------
    #  Write record cluster
    # ------------------------------------------------------------------

    def writeRecordCluster(self, recordCluster, recordClusterAttr, debugPath=None):
        """Write a form changeset: the record, its related-one and related-many records.

        ``recordCluster`` is the Bag of changed fields and relation nodes;
        ``recordClusterAttr`` carries ``_pkey``, ``_newrecord``, ``_deleterecord``
        and ``lastTS``. The method removes the relation nodes from
        ``recordCluster`` and writes ``lastTS_<relation>`` into
        ``recordClusterAttr``. It returns the written record as a dict, or None
        after a delete. It never commits: the caller owns the transaction.
        """
        with self.db._write_operation():
            main_changeSet, relatedOne, relatedMany = self._splitRecordCluster(recordCluster, debugPath=debugPath)
            isNew = recordClusterAttr.get('_newrecord')
            toDelete = recordClusterAttr.get('_deleterecord')
            pkey = recordClusterAttr.get('_pkey')
            noTestForMerge = self.model.attributes.get('noTestForMerge') or self.model.pkg.attributes.get('noTestForMerge')
            if isNew and toDelete:
                return None
            if isNew:
                main_record = {node.label: self._cluster_value(node.value) for node in main_changeSet or ()}
            else:
                old_record = self._reread(pkey)
                if old_record is None:
                    raise self.exception('save', record={self.model.pkey: pkey},
                                         msg='Another user deleted the record. Operation aborted.')
                main_record = deepcopy(old_record)
                if main_changeSet or toDelete:
                    lastTs = recordClusterAttr.get('lastTS')
                    if lastTs and not self.lastTS:
                        raise ValueError(f'{self.fullname}: lastTS received, but the table has no lastTS column')
                    changed_TS = bool(lastTs) and str(lastTs) != str(main_record[self.lastTS])
                    if changed_TS and (self.model.attributes.get('noChangeMerge') or toDelete):
                        raise self.exception('save', record=main_record,
                                             msg='Another user modified the record. Operation aborted.',
                                             lastTS=lastTs, currentTS=str(main_record[self.lastTS]))
                    if toDelete:
                        self.delete(old_record)
                        return None
                    testForMerge = not noTestForMerge and (changed_TS or not lastTs)
                    for fnode in main_changeSet:
                        fname = fnode.label
                        if testForMerge:
                            incompatible = False
                            if fnode.get_attr('_gnrbag'):
                                pass
                            elif fnode.value != main_record.get(fname):
                                incompatible = fnode.get_attr('oldValue') != main_record.get(fname)
                            if incompatible:
                                raise self.exception(
                                    'save', record=main_record,
                                    msg=('Incompatible changes: another user modified field '
                                         '%(fldname)s from %(oldValue)s to %(newValue)s'),
                                    fldname=fname, oldValue=fnode.get_attr('oldValue'),
                                    newValue=main_record.get(fname))
                        main_record[fname] = self._cluster_value(fnode.value)

            for rel_name, rel_recordClusterNode in relatedOne.items():
                joiner = self._cluster_joiner('@' + rel_name, 'O')
                rel_tblobj = self.db.table(joiner['one_relation'].rsplit('.', 1)[0])
                rel_record = rel_tblobj.writeRecordCluster(rel_recordClusterNode.value,
                                                           rel_recordClusterNode.attr)
                if rel_record is None:
                    raise UnsupportedFeatureError(
                        f'{self.fullname}.@{rel_name}: a record cluster cannot delete a related-one record')
                self._copy_relation_key(joiner['one_relation'], rel_record,
                                        joiner['many_relation'], main_record)
                recordClusterAttr[f'lastTS_{rel_name}'] = (
                    str(rel_record[rel_tblobj.lastTS]) if rel_tblobj.lastTS else None)

            invalid_column = self.model.attributes.get('invalidFields')
            if invalid_column:
                if invalid_column not in self.model.columns:
                    raise ValueError(f'{self.fullname}: invalidFields must name a physical column')
                invalid = recordClusterAttr.get('_invalidFields')
                main_record[invalid_column] = json.dumps(invalid) if invalid else None
            if isNew:
                self.insert(main_record)
            elif main_changeSet or (relatedOne and main_record != old_record):
                self.update(main_record, old_record=dict(old_record), pkey=pkey)

            for rel_name, rel_recordClusterNode in relatedMany.items():
                rel_recordCluster = rel_recordClusterNode.value
                rel_recordClusterAttr = rel_recordClusterNode.attr
                if rel_name.endswith('_removed'):
                    rel_name = rel_name[:-8]
                joiner = self._cluster_joiner(rel_name, 'M')
                many_tblobj = self.db.table(joiner['many_relation'].rsplit('.', 1)[0])
                if rel_recordClusterAttr.get('one_one', None):
                    self._copy_relation_key(joiner['one_relation'], main_record,
                                            joiner['many_relation'], rel_recordCluster)
                    many_tblobj.writeRecordCluster(rel_recordCluster, rel_recordClusterAttr)
                else:
                    for sub_recordClusterNode in rel_recordCluster:
                        if (sub_recordClusterNode.attr.get('_newrecord')
                                and not sub_recordClusterNode.attr.get('_deleterecord')):
                            if sub_recordClusterNode.value is None:
                                sub_recordClusterNode.value = Bag()
                            self._copy_relation_key(joiner['one_relation'], main_record,
                                                    joiner['many_relation'], sub_recordClusterNode.value)
                        many_tblobj.writeRecordCluster(sub_recordClusterNode.value,
                                                       sub_recordClusterNode.attr)
            return main_record

    @staticmethod
    def _cluster_value(value):
        """Keep change tracking in the submitted Bag, outside persisted XML."""
        if not isinstance(value, Bag):
            return value
        result = deepcopy(value)
        pending = [result]
        while pending:
            for node in pending.pop().nodes:
                node.del_attr('__old', '_newrecord')
                if isinstance(node.value, Bag):
                    pending.append(node.value)
        return result

    def _splitRecordCluster(self, recordCluster, debugPath=None):
        """Remove the ``@`` relation nodes from ``recordCluster``; return it with the related-one and related-many nodes."""
        relatedOne = {}
        relatedMany = {}
        if recordCluster:
            for n in reversed(list(recordCluster.nodes)):
                if not n.label.startswith('@'):
                    continue
                node = recordCluster.pop_node([n.label])
                if node.value is None:
                    # A relation node without a cluster carries nothing to write (genropy#998).
                    continue
                mode = node.get_attr('mode')
                if mode is None:
                    # Cluster copies can lose the wire attribute (genropy#998): the model knows the mode.
                    mode = self._cluster_joiner(node.label.removesuffix('_removed'))['mode']
                if mode == 'O':
                    relatedOne[node.label[1:]] = node
                else:
                    relatedMany[node.label] = node
        if debugPath is not None:
            # The caller supplies the directory. Relation names come from input, so
            # validate each name against the model before creating any files.
            dumps = [(self.name, recordCluster)]
            for name, node in relatedOne.items():
                self._cluster_joiner('@' + name, 'O')
                dumps.append((name, node.value))
            for name, node in relatedMany.items():
                self._cluster_joiner(name.removesuffix('_removed'), 'M')
                dumps.append((name, node.value))
            directory = Path(debugPath)
            directory.mkdir(parents=True, exist_ok=True)
            for name, data in dumps:
                if Path(name).name != name or '\\' in name:
                    raise ValueError('Invalid cluster file name')
                if data is not None:
                    data.to_xml(str(directory / (name + '.xml')))
        return recordCluster, relatedOne, relatedMany

    def _cluster_joiner(self, label, mode=None):
        """The model joiner of relation ``label``; legacy relatedColumnJoiner and getRelationBlock.

        ``mode`` is the direction the cluster node declares. A virtual relation is read-only.
        """
        node = self.db.model.relations.get_node(f'{self.fullname}.{label}')
        if node is None:
            raise ValueError(f'{self.fullname}: {label} is not a relation of the table')
        if node.attr.get('virtual'):
            raise UnsupportedFeatureError(f'{self.fullname}.{label}: a virtual relation is read-only')
        if mode is not None and node.attr['mode'] != mode:
            raise ValueError(f'{self.fullname}.{label}: the cluster node has mode {mode!r}, '
                             f'the model relation has mode {node.attr["mode"]!r}')
        return node.attr

    def _copy_relation_key(self, source_column, source, target_column, target):
        """Copy the key of ``source_column`` in ``source`` to ``target_column`` in ``target``.

        Composite columns copy each physical member. ``target`` is a dict or a cluster Bag.
        """
        source_table, source_fld = source_column.rsplit('.', 1)
        target_table, target_fld = target_column.rsplit('.', 1)
        source_fields = self.db.table(source_table).model.physical_columns(source_fld)
        target_fields = self.db.table(target_table).model.physical_columns(target_fld)
        for target_name, source_name in zip(target_fields, source_fields):
            if isinstance(target, Bag):
                target.set_item([target_name], source[source_name])
            else:
                target[target_name] = source[source_name]

    # ------------------------------------------------------------------
    #  Keys
    # ------------------------------------------------------------------

    @property
    def pkeys(self):
        """Physical key columns: the components of a composite key, else the key."""
        return self.db.write_compiler.pkeys(self.model)

    def checkPkey(self, record):
        """Assign a generated key when the key is None or ''; True if the key was missing.

        A key the database generates (``sql_default``) is left to the database.
        """
        pkey = self.model.pkey
        if record.get(pkey) not in (None, ''):
            return False
        if self._pkey_from_database():
            return True
        value = self.newPkeyValue(record=record)
        if value is not None:
            record[pkey] = value
        return True

    def _pkey_from_database(self):
        """Whether the pkey column declares ``sql_default``: the database assigns it."""
        column = self.model.columns.get(self.model.pkey)
        return column is not None and (column.dtype in ('serial', 'serial4')
                                       or sql_attribute_declared(column.attributes, 'default'))

    def newPkeyValue(self, record=None):
        """Override to generate keys; the default follows ``pkeyValue``."""
        return self.pkeyValue(record=record)

    def pkeyValue(self, record=None):
        """GenroPy pkeyValue: the default strategies, in their order."""
        model = self.model
        keys = self.pkeys
        if len(keys) > 1:
            return toTypedJSON([record[name] for name in keys])
        column = model.columns[model.pkey]
        attributes = column.attributes
        if column.dtype in _INTEGER_DTYPES:
            rows = self.query(columns=f'max(${model.pkey}) AS last').fetch()
            return (rows[0]['last'] or 0) + 1
        if not record:
            return get_uuid()
        pkey_columns = model.attributes.get('pkey_columns')
        if pkey_columns:
            joiner = model.attributes.get('pkey_columns_joiner') or '_'
            return joiner.join(str(record.get(name)) for name in split_names(pkey_columns)
                               if record.get(name) is not None)
        syscode = record.get('__syscode')
        if syscode:
            size = attributes.get('size')
            return syscode.ljust(int(size), '_') if size and ':' not in size else syscode
        if column.dtype in _UUID_DTYPES and attributes.get('size') in ('22', ':22', None):
            return get_uuid()
        return None

    # ------------------------------------------------------------------
    #  Field triggers
    # ------------------------------------------------------------------

    def _doFieldTriggers(self, triggerEvent, record, **kwargs):
        """Column triggers of ``triggerEvent``, in column declaration order."""
        for name, column in self.model.columns.items():
            trigger = column.attributes.get(triggerEvent)
            if not trigger:
                continue
            if callable(trigger):
                trigger(record, name)
                continue
            trigger_table = column.attributes.get('trigger_table')
            target = self.db.table(trigger_table) if trigger_table else self
            getattr(target, f'trigger_{trigger}')(record, fldname=name, tblname=self.fullname, **kwargs)

    # ------------------------------------------------------------------
    #  Related records
    # ------------------------------------------------------------------

    def _relations_many(self):
        """Joiners of the relations pointing to this table (mode 'M')."""
        joiners = []
        for node in self.model.relations:
            joiner = node.attr.get('joiner')
            if joiner and joiner.get('mode') == 'M':
                joiners.append(joiner)
        return joiners

    def _related_rows(self, joiner, value):
        mpkg, mtbl, mfld = joiner['many_relation'].split('.')
        related = self.db.table(f'{mpkg}.{mtbl}')
        columns = ','.join(f'${name}' for name in related.model.columns)
        rows = related.query(columns=columns, where=f'${mfld} = :pid', pid=value, for_update=True,
                             excludeDraft=False, excludeLogicalDeleted=False,
                             ignorePartition=True).fetch()
        return related, mfld, [dict(row) for row in rows]

    def deleteRelated(self, record):
        """Apply ``onDelete`` of the relations pointing to this table."""
        for joiner in self._relations_many():
            action, _, message = (joiner.get('onDelete') or 'ignore').partition(':')
            action = action.lower()
            if action == 'ignore':
                continue
            ofld = joiner['one_relation'].split('.')[2]
            related, mfld, rows = self._related_rows(joiner, record[ofld])
            remaining = []
            for row in rows:
                parent = self.currentTrigger
                scheduled = False
                while parent:
                    original = parent.old_record if parent.old_record is not None else parent.record
                    if parent.event == 'delete' and parent.table == related.fullname and original:
                        if all(original.get(name) == row.get(name) for name in related.pkeys):
                            scheduled = True
                            break
                    parent = parent.parent
                if not scheduled:
                    remaining.append(row)
            rows = remaining
            if not rows:
                continue
            if action == 'raise':
                raise self.exception('delete', record=record,
                                     msg=message or 'Record referenced in table %(reltable)s',
                                     reltable=related.fullname)
            if action == 'cascade':
                for row in rows:
                    if related._reread(related._record_key(row)) is not None:
                        related.delete(row, ignore_partition=True)
            elif action == 'setnull':
                for row in rows:
                    old = dict(row)
                    row[mfld] = None
                    related.update(row, old, ignore_partition=True)

    def archiveRelatedRecords(self, record, archive_ts):
        """Set ``archive_ts`` on the logical-deletion field of the cascade children that have one."""
        for joiner in self._relations_many():
            if (joiner.get('onDelete') or 'raise').partition(':')[0].lower() != 'cascade':
                continue
            mpkg, mtbl, mfld = joiner['many_relation'].split('.')
            related = self.db.table(f'{mpkg}.{mtbl}')
            if not related.logicalDeletionField:
                continue
            ofld = joiner['one_relation'].split('.')[2]
            related.query(where=f'${mfld} = :pid', pid=record[ofld], excludeDraft=False,
                          excludeLogicalDeleted=False).update({related.logicalDeletionField: archive_ts})

    def updateRelated(self, record, old_record=None):
        """Apply ``onUpdate`` of the relations whose referenced key changed."""
        for joiner in self._relations_many():
            action = (joiner.get('onUpdate') or '').lower()
            if not action or action == 'ignore':
                continue
            if old_record is None:
                raise ValueError(f'{self.fullname}: onUpdate of {joiner["many_relation"]} requires old_record')
            ofld = joiner['one_relation'].split('.')[2]
            if record.get(ofld) == old_record.get(ofld):
                continue
            related, mfld, rows = self._related_rows(joiner, old_record[ofld])
            if not rows:
                continue
            if action == 'raise':
                raise self.exception('save', record=record, msg='Record referenced in table %(reltable)s',
                                     reltable=related.fullname)
            if action == 'cascade':
                for row in rows:
                    old = dict(row)
                    row[mfld] = record[ofld]
                    related.update(row, old_record=old)
