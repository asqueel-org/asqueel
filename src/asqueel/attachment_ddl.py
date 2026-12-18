"""PostgreSQL attachment triggers, managed by the normal migration renderer."""
from __future__ import annotations


# All generated link tables use the same physical file_id. An UPDATE that
# replaces the file locks both rows in stable order before changing counts.
_REFERENCES = """BEGIN
IF TG_OP = 'UPDATE' THEN
  IF NEW.file_id IS NOT DISTINCT FROM OLD.file_id THEN RETURN NULL; END IF;
  PERFORM id FROM _asql_.attachment_file
    WHERE id IN (OLD.file_id, NEW.file_id) ORDER BY id FOR NO KEY UPDATE;
END IF;
IF TG_OP <> 'DELETE' THEN
  UPDATE _asql_.attachment_file
     SET ref_count = ref_count + 1, orphan_since = NULL
   WHERE id = NEW.file_id AND NOT deleting;
  IF NOT FOUND THEN RAISE EXCEPTION 'Attachment file unavailable'; END IF;
END IF;
IF TG_OP <> 'INSERT' THEN
  UPDATE _asql_.attachment_file
     SET ref_count = ref_count - 1,
         orphan_since = CASE WHEN ref_count = 1 THEN clock_timestamp() END
   WHERE id = OLD.file_id AND ref_count > 0;
  IF NOT FOUND THEN RAISE EXCEPTION 'Invalid attachment reference count'; END IF;
END IF;
RETURN NULL;
END;"""

# TRUNCATE bypasses row triggers. Aggregate references while the table is
# still populated. regclass quotes the relation supplied by PostgreSQL.
_TRUNCATE = """BEGIN
EXECUTE format('UPDATE _asql_.attachment_file f
    SET ref_count = f.ref_count - removed.n,
        orphan_since = CASE WHEN f.ref_count = removed.n THEN clock_timestamp() END
   FROM (SELECT file_id, count(*) AS n FROM %s GROUP BY file_id) removed
  WHERE f.id = removed.file_id', TG_RELID::regclass);
RETURN NULL;
END;"""

_GUARD = """BEGIN
IF TG_OP = 'DELETE' THEN
  IF OLD.orphan_since IS NOT NULL AND NOT OLD.is_foreign_document AND NOT OLD.deleting THEN
    RAISE EXCEPTION 'Managed attachment still in trash';
  END IF;
  RETURN OLD;
ELSIF TG_OP = 'INSERT' THEN
  IF NEW.ref_count <> 0 OR NEW.orphan_since IS NOT NULL OR NEW.deleting THEN
    RAISE EXCEPTION 'Invalid initial attachment state';
  END IF;
  IF (NEW.filepath IS NULL) = (NEW.external_url IS NULL)
     OR btrim(coalesce(NEW.filepath, NEW.external_url)) = ''
     OR (NEW.external_url IS NOT NULL AND NOT NEW.is_foreign_document) THEN
    RAISE EXCEPTION 'Expected a file path or a foreign URL';
  END IF;
ELSIF TG_OP = 'UPDATE' THEN
  IF NEW.filepath IS DISTINCT FROM OLD.filepath OR NEW.id IS DISTINCT FROM OLD.id
     OR NEW.external_url IS DISTINCT FROM OLD.external_url
     OR NEW.is_foreign_document IS DISTINCT FROM OLD.is_foreign_document THEN
    RAISE EXCEPTION 'Attachment identity is immutable';
  END IF;
  IF NEW.ref_count < 0 OR (NEW.ref_count > 0 AND NEW.orphan_since IS NOT NULL)
     OR (NEW.deleting AND (NEW.orphan_since IS NULL OR NEW.is_foreign_document))
     OR (OLD.deleting AND NOT NEW.deleting)
     OR (pg_trigger_depth() = 1 AND (NEW.ref_count <> OLD.ref_count
          OR NEW.orphan_since IS DISTINCT FROM OLD.orphan_since)) THEN
    RAISE EXCEPTION 'Invalid attachment state';
  END IF;
END IF;
RETURN NEW;
END;"""


def declare_triggers(root, tables):
    from asqueel_migration import new_function_item, new_trigger_item

    schema = '_asql_'
    prefix = '_asql_atc_'
    root['program_prefix'] = '_asql_' if root.get('program_prefix') else prefix
    functions = root['schemas'][schema].setdefault('functions', {})
    for kind, body, timing, events, scope in (
        ('references', _REFERENCES, 'AFTER', ['INSERT', 'UPDATE', 'DELETE'], 'ROW'),
        ('truncate', _TRUNCATE, 'BEFORE', ['TRUNCATE'], 'STATEMENT'),
        ('guard', _GUARD, 'BEFORE', ['INSERT', 'UPDATE', 'DELETE'], 'ROW'),
    ):
        name = prefix + kind
        func = new_function_item(schema, name, {'return_type': 'trigger', 'body': body})
        functions[func['entity_name']] = func
        for key, table in tables.items():
            applies = key == (schema, 'attachment_file') if kind == 'guard' else table['atc_link']
            if applies:
                table['item'].setdefault('triggers', {})[name] = new_trigger_item(
                    table['schema'], table['name'], name, {
                        'timing': timing, 'events': events, 'for_each': scope,
                        'function_schema': schema, 'function_name': name,
                    })
