"""Render document synchronization as ordinary migration functions and triggers."""
from __future__ import annotations

import hashlib
from string import Formatter

from .errors import MigrationError


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _literal(value):
    return "E'" + value.replace('\\', '\\\\').replace("'", "''") + "'"


def _table(table):
    return _quote(table['schema']) + '.' + _quote(table['name'])


def _column(table, field):
    return _quote(table['names'][field])


def _title(table, template, dependencies):
    if not template:
        return 'NULL'
    parts = []
    for literal, field, fmt, conversion in Formatter().parse(template):
        if literal:
            parts.append(_literal(literal))
        if field is not None:
            if fmt or conversion or field not in table['fields'] or table['fields'][field].get('encrypted'):
                raise ValueError(f"{table['key']}: invalid fullText name field {field!r}")
            dependencies.add(_column(table, field))
            parts.append(f"coalesce(src.{_column(table, field)}::text, '')")
    return ' || '.join(parts)


def _sync(table, catalog, spec):
    field = spec['field']
    attrs = table['fields'][field]
    fk, parent = attrs['fts_source'], attrs['fts_parent']
    source, dest = _table(table), _table(catalog)
    pk = _quote(table['pkey'][0])
    text = 'src.' + _column(table, field) + '::text'
    lang = _literal(attrs['fts_language'])
    preprocess = spec.get('preprocess')
    processor = _literal('ocr' if preprocess is True else str(preprocess)) if preprocess else 'NULL'
    dependencies = {pk, _column(table, field)}
    title = _title(table, spec.get('name'), dependencies)
    kind = _literal(spec.get('document_type') or '.'.join(table['key']))
    names = [fk, 'source_fkey', 'source_column', 'document_language', 'document_type', 'name',
             'document', 'document_text', 'document_hash', 'preprocess']
    values = ['src.' + pk, _literal(fk), _literal(field), lang, kind, title,
              text if preprocess else 'NULL', 'NULL' if preprocess else text, f'md5({text})', processor]
    if parent:
        names.append(parent)
        reference = _column(table, spec['maintable_pkey'])
        dependencies.add(reference)
        values.append('src.' + reference)
    # A parent change alone must not discard an already extracted document.
    changed = ('d.document_hash IS DISTINCT FROM excluded.document_hash OR '
               'd.preprocess IS DISTINCT FROM excluded.preprocess')
    updates = [f'{n}=excluded.{n}' for n in names[4:] if n != 'document_text']
    updates.append('document_text=' + (f'CASE WHEN {changed} THEN NULL ELSE d.document_text END'
                                       if preprocess else 'excluded.document_text'))
    for name in ('extraction_ts', 'extraction_error'):
        updates.append(f'{name}=CASE WHEN {changed} THEN NULL ELSE d.{name} END')
    insert = f"INSERT INTO {dest} AS d ({', '.join(names)}) SELECT {', '.join(values)}"
    conflict = (f"ON CONFLICT ({fk}, source_column, document_language) WHERE source_fkey={_literal(fk)} "
                f"DO UPDATE SET {', '.join(updates)};")
    match = f"source_fkey={_literal(fk)} AND source_column={_literal(field)}"
    unchanged = ' AND '.join(f'NEW.{col} IS NOT DISTINCT FROM OLD.{col}' for col in sorted(dependencies))
    trigger = f"""IF TG_OP = 'DELETE' THEN
  DELETE FROM {dest} WHERE {match} AND {fk}=OLD.{pk};
ELSIF TG_OP = 'UPDATE' AND {unchanged} THEN
  NULL;
ELSIF NEW.{_column(table, field)} IS NULL THEN
  DELETE FROM {dest} WHERE {match} AND {fk}=NEW.{pk};
ELSE
  {insert} FROM (SELECT NEW.*) AS src {conflict}
END IF;"""
    # A reconfigured field can lose or switch parents. Clear stale contexts
    # only on its own documents, even if another field still uses that FK.
    reset = [f'document_language={lang}']
    stale = [f'document_language IS DISTINCT FROM {lang}']
    for link in catalog['fts_links']:
        if link not in (fk, parent):
            reset.append(f'{link}=NULL')
            stale.append(f'{link} IS NOT NULL')
    # A field may have been cleared while its declaration was disabled.
    backfill = f"""DELETE FROM {dest} AS d USING {source} AS src
WHERE d.source_fkey={_literal(fk)} AND d.source_column={_literal(field)}
  AND d.{fk}=src.{pk} AND {text} IS NULL;
UPDATE {dest} SET {', '.join(reset)}
WHERE {match} AND ({' OR '.join(stale)});
{insert} FROM {source} AS src WHERE {text} IS NOT NULL {conflict}"""
    return trigger, backfill


def _definitions(tables, catalog):
    yield catalog, 'BEFORE', ['INSERT', 'UPDATE'], """BEGIN
IF TG_OP = 'UPDATE' AND NEW.document_language IS NOT DISTINCT FROM OLD.document_language
    AND NEW.document_text IS NOT DISTINCT FROM OLD.document_text AND OLD.document_tsv IS NOT NULL THEN
  NEW.document_tsv := OLD.document_tsv;
ELSE
  NEW.document_tsv := to_tsvector(NEW.document_language::regconfig, NEW.document_text);
END IF;
RETURN NEW;
END;""", f'UPDATE {_table(catalog)} SET document_text=document_text WHERE document_tsv IS NULL;'
    for table in tables.values():
        actions, fills = [], []
        for spec in table['fts_sources']:
            action, fill = _sync(table, catalog, spec)
            actions.append(action)
            fills.append(fill)
        if actions:
            body = 'BEGIN\n' + '\n'.join(actions) + '\nRETURN NULL;\nEND;'
            yield table, 'AFTER', ['INSERT', 'UPDATE', 'DELETE'], body, '\n'.join(fills)


def declare_documents(root, tables, catalog):
    """Describe physical entities only. The migration engine owns comparison and execution."""
    try:
        from asqueel_migration import new_function_item, new_trigger_item
    except ImportError as error:
        raise MigrationError('Document mode requires asqueel-migration with PostgreSQL functions and triggers') from error

    prefix = root['program_prefix'] = '_asql_fts_'
    schema = catalog['schema']
    functions = root['schemas'][schema].setdefault('functions', {})
    for table, timing, events, body, fill in _definitions(tables, catalog):
        name = prefix + hashlib.sha256(_table(table).encode()).hexdigest()[:20]
        function = new_function_item(schema, name, {'return_type': 'trigger', 'body': body})
        functions[function['entity_name']] = function
        table['item'].setdefault('triggers', {})[name] = new_trigger_item(
            table['schema'], table['name'], name, {
                'timing': timing, 'events': events, 'function_schema': schema, 'function_name': name,
            }, on_change_sql=fill)
