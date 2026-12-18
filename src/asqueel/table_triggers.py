"""Overridable write hooks of a table, as GenroPy TriggersMixin (fa35e5ad).

Reference gnr/sql/gnrsqltable/triggers.py:117-185 and table.py:92-120. The
counter hooks run declared numbering rules. Other base hooks do nothing. The
write cycle in db_write.py calls them in the GenroPy order.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .errors import EXCEPTIONS


class TriggersMixin:
    """Table hooks called by the write cycle; overridable by application tables."""

    def trigger_onInserting(self, record):
        """Before the INSERT; changes to ``record`` reach the SQL."""

    def trigger_onInserted(self, record):
        """After the INSERT, in the same transaction."""

    def trigger_onUpdating(self, record, old_record=None):
        """Before the UPDATE; changes to ``record`` reach the SQL."""

    def trigger_onUpdated(self, record, old_record=None):
        """After the UPDATE, in the same transaction."""

    def trigger_onDeleting(self, record):
        """Before the related actions and the DELETE."""

    def trigger_onDeleted(self, record):
        """After the DELETE, in the same transaction."""

    def protect_update(self, record, old_record=None):
        """Raise ``self.exception('protect_update', ...)`` to refuse an update."""

    def protect_delete(self, record):
        """Raise ``self.exception('protect_delete', ...)`` to refuse a delete."""

    def protect_validate(self, record, old_record=None):
        """Raise ``self.exception('protect_validate', ...)`` to refuse the values."""

    def trigger_assignCounters(self, record=None, old_record=None):
        """Assign counter values before the INSERT or UPDATE."""
        from .numbering import assign
        assign(self, record, old_record)

    def trigger_releaseCounters(self, record=None):
        """Release counter values after the DELETE."""
        from .numbering import deleted
        deleted(self, record)

    def trigger_setTSNow(self, record, fldname, **kwargs):
        """sysFields timestamp: aware UTC for a ``DHZ`` column, naive local otherwise."""
        if self.model.columns[fldname].dtype == 'DHZ':
            record[fldname] = datetime.now(timezone.utc)
        else:
            record[fldname] = datetime.now()

    def trigger_setCurrentUser(self, record, fldname, **kwargs):
        """sysFields user: the ``user`` of the current environment."""
        record[fldname] = self.db.currentUser

    def trigger_hierarchical_before(self, record, fldname, old_record=None, **kwargs):
        self.hierarchicalHandler.trigger_before(record, old_record=old_record)

    def trigger_hierarchical_after(self, record, fldname, old_record=None, **kwargs):
        self.hierarchicalHandler.trigger_after(record, old_record=old_record)

    def exception(self, exception, record=None, msg=None, **kwargs):
        """The exception named ``exception`` (or that class), ready to raise."""
        if isinstance(exception, str):
            name = exception
            exception = EXCEPTIONS.get(name)
            if exception is None:
                raise ValueError(f'Unknown exception name: {name!r}')
        rowcaption = ''
        if record:
            rowcaption = str(record.get(self.model.pkey) or '')
        return exception(msg, tablename=self.fullname, rowcaption=rowcaption, **kwargs)
