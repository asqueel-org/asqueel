"""Recognize complete, local expressions before rendering dialect SQL.

These nodes describe a calculation within one source, not a result column
or a key for sharing work across aliases. Unknown SQL stays with the compiler.
"""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Field:
    table: str
    name: str
    dtype: str | None


@dataclass(frozen=True)
class DatePart:
    part: str
    field: Field

    def sql(self, adapter):
        return adapter.extract_part(self.part, '$' + self.field.name)


_REFERENCE = re.compile(r'\$(\w+)')
_YEAR = re.compile(r'EXTRACT\s*\(\s*YEAR\s+FROM\s+(.+)\)', re.I | re.S)


def _unwrap(text):
    # Only a single field or extract may remain. No SQL fragments are replaced.
    text = text.strip()
    while text.startswith('(') and text.endswith(')'):
        text = text[1:-1].strip()
    return text


def local_expression(table, name, part=None):
    """Follow static, same-row references, stopping at every opaque boundary."""
    seen = set()
    while name not in seen:
        seen.add(name)
        field = table.columns.get(name)
        if field is not None:
            ref = Field(table.fullname, field.name, field.dtype)
            if part is None:
                return ref
            return DatePart(part, ref) if part == 'YEAR' and ref.dtype == 'D' else None

        col = table.virtual_columns.get(name)
        if col is None or col.structnode is None:
            return None
        attrs = col.attributes
        if col.tag == 'aliasColumn':
            text = attrs.get('relation_path')
        elif col.tag == 'formulaColumn':
            if any(k in ('select', 'exists') or k.startswith(('var_', 'select_', 'exists_'))
                   for k in attrs):
                return None
            text = attrs.get('sql_formula')
        else:
            return None
        if not isinstance(text, str):
            return None
        text = _unwrap(text)
        extract = _YEAR.fullmatch(text)
        if extract:
            if part is not None or col.tag != 'formulaColumn':
                return None
            part = 'YEAR'
            text = _unwrap(extract[1])
        match = _REFERENCE.fullmatch(text)
        if not match:
            return None
        name = match[1]
    # The ordinary resolver reports the cycle, with its original diagnostics.
    return None
