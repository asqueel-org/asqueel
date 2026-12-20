"""Static pivot domains for relation aggregates. No data read during compilation."""
from dataclasses import dataclass
import re

from ._legacy_sql import split_sql
from ._many_aggregates import aggregate_columns
from ._projection_names import REQUIRES_ALIAS

_OPTION = re.compile(r'pivot\s*=\s*(.*)', re.I | re.S)
_EXTRACT = re.compile(r'EXTRACT\s*\(\s*(YEAR|MONTH|DAY|HOUR|MINUTE|SECOND)\s+FROM\s+(.+)\)', re.I | re.S)
_FIELD = re.compile(r'(?:\$\w+|(?:@\w+\.)+\w+)')
_MAX_COLUMNS = 1024


@dataclass(frozen=True)
class Bucket:
    field: str
    part: str | None
    value: int | str

    def condition(self, adapter):
        dimension = adapter.extract_part(self.part, self.field) if self.part else self.field
        # The domain parser admits only integers and identifier characters.
        literal = str(self.value) if isinstance(self.value, int) else f"'{self.value}'"
        return f'{dimension} = {literal}'


def _domain(text):
    if not (text.startswith('[') and text.endswith(']')):
        raise ValueError('pivot requires a literal list or [start:stop]')
    body = text[1:-1].strip()
    bounds = re.fullmatch(r'(-?\d+)\s*:\s*(-?\d+)', body)
    if bounds:
        start, stop = map(int, bounds.groups())
        if start >= stop or stop - start > _MAX_COLUMNS:
            raise ValueError('Invalid or oversized pivot range')
        return range(start, stop)
    values = []
    if not body or body.endswith(','):
        raise ValueError('Expected a nonempty pivot domain')
    for item in split_sql(body):
        item = item.strip()
        if re.fullmatch(r'-?\d+', item):
            value = int(item)
        elif re.fullmatch(r"""(['"])(\w+)\1""", item):
            value = item[1:-1]
        else:
            raise ValueError('pivot values must be integers or quoted words')
        if values and type(value) is not type(values[0]):
            raise ValueError('Use one value type in a pivot domain')
        values.append(value)
    return values


def expand_measures(arguments, path):
    options, measures = [], []
    for arg in arguments:
        match = _OPTION.fullmatch(arg.strip())
        if match:
            options.append(match[1].strip())
        else:
            measures.append(arg)
    if not options:
        for measure in aggregate_columns(arguments, path):
            yield (*measure, None)
        return
    if len(options) != 1 or not options[0].startswith('(') or not options[0].endswith(')'):
        raise ValueError('Use one pivot=(dimension, [values]) per aggregate()')
    args = split_sql(options[0][1:-1])
    if len(args) != 2 or options[0][1:-1].rstrip().endswith(','):
        raise ValueError('pivot requires a dimension and a domain')
    dimension, domain = (x.strip() for x in args)
    extract = _EXTRACT.fullmatch(dimension)
    part, field = (extract[1].upper(), extract[2].strip()) if extract else (None, dimension)
    if not _FIELD.fullmatch(field):
        raise ValueError('pivot requires a field, relation path or EXTRACT(part FROM $field)')
    values = _domain(domain)
    columns = aggregate_columns(measures, path)
    if len(values) * len(columns) > _MAX_COLUMNS:
        raise ValueError(f'pivot can expand to at most {_MAX_COLUMNS} columns')
    seen = set()
    for value in values:
        if part and not isinstance(value, int):
            raise ValueError('EXTRACT pivot values must be integers')
        bucket = Bucket(field, part, value)
        suffix = str(value).replace('-', 'minus_')
        for expression, alias, mode, default in columns:
            if mode:
                raise ValueError('pivot requires scalar measures')
            base = alias or default
            if base is REQUIRES_ALIAS or not re.fullmatch(r'[^\W\d]\w*', base):
                raise ValueError('Use a simple AS alias for this pivot measure')
            label = f'{base}_{suffix}'
            if label.casefold() in seen:
                raise ValueError(f'Duplicate pivot column: {label}')
            seen.add(label.casefold())
            yield expression, None, None, label, bucket
