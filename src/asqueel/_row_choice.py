"""Parse ordered row selections in the related table's expression scope."""
import re
from dataclasses import dataclass

from ._legacy_sql import split_sql


@dataclass(frozen=True)
class Selection:
    condition: str
    order: tuple[tuple[str, str], ...]
    table: str | None = None
    operator: str = '@'
    query: dict | None = None


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1].replace(value[0] * 2, value[0])
    return value


def ordering(terms, default='ASC'):
    result = []
    for term in terms:
        expr = term.strip()
        suffix = re.search(r'\s+(ASC|DESC)$', expr, re.I)
        direction = suffix[1].upper() if suffix else default
        if suffix:
            expr = expr[:suffix.start()].strip()
        if not expr or not re.search(r'[$@]\w+', expr) or re.search(r'\s(?:ASC|DESC)$', expr, re.I):
            raise ValueError('Row choice requires one or more $fields or related expressions')
        result.append((expr, direction))
    return tuple(result)


def validate_query(query, *, inherited):
    if not isinstance(query, dict):
        raise ValueError('Relation query requires a mapping')
    unknown = query.keys() - {'table', 'columns', 'where', 'group_by', 'having'}
    if unknown:
        raise ValueError(f'Unsupported relation query option: {sorted(unknown)[0]}')
    for key, value in query.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'Relation query requires nonempty {key}')
    if not query.get('columns'):
        raise ValueError('Relation query requires columns')
    if inherited and 'table' in query:
        raise ValueError('A relation query inherits its table from the relation')
    if not inherited and not (query.get('table') and query.get('where')):
        raise ValueError('A standalone relation query requires table and where')
    if 'having' in query and 'group_by' not in query:
        raise ValueError('Relation query having requires group_by')


def _query_options(text):
    if not (text.startswith('(') and text.endswith(')')):
        raise ValueError('Inline query requires query=(...)')
    query = {}
    for item in split_sql(text[1:-1]):
        name, sep, value = item.partition('=')
        name, value = name.strip(), value.strip()
        if not sep or name in query or not value:
            raise ValueError(f'Invalid or repeated query option: {name}')
        if name in ('columns', 'group_by') and value.startswith('(') and value.endswith(')'):
            value = value[1:-1].strip()
        query[name] = _unquote(value)
    return query


def selection(operation, arguments):
    if operation != '@':
        if not arguments:
            raise ValueError(f'{operation} requires one or more $fields')
        return Selection('', ordering(arguments, 'DESC' if operation == '@max' else 'ASC'), operator=operation)
    options = {}
    terms = []
    for i, arg in enumerate(arguments):
        arg = arg.strip()
        option = re.fullmatch(r'(\w+)\s*=\s*(.*)', arg, re.S)
        if option:
            key, value = option.groups()
        elif i == 0:
            key, value = 'condition', arg
        elif 'order_by' in options:
            terms.append(arg)
            continue
        else:
            raise ValueError('Expected condition or order_by in @()')
        if key not in ('condition', 'order_by', 'table', 'limit', 'query') or key in options or not value:
            raise ValueError(f'Invalid or repeated @() option: {key}')
        options[key] = _unquote(value.strip())
        if not options[key].strip():
            raise ValueError(f'Empty @() option: {key}')
        if key == 'order_by':
            terms.extend(split_sql(options[key]))
    if options.get('limit', '1') != '1':
        raise ValueError('@() always selects at most one row (limit=1)')
    query = None
    if 'query' in options:
        if 'table' in options:
            raise ValueError('Specify table inside query')
        query = _query_options(options['query'])
    return Selection(options.get('condition', ''), ordering(terms), options.get('table'), query=query)
