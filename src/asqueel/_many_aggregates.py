"""Approved aggregate arguments, using the existing legacy text helpers.

This expands a projection into child columns, aggregation modes and output names. Field
resolution, correlation, SQL assembly and bindings stay in the SELECT compiler.
"""
import re

from ._legacy_sql import split_sql
from ._projection_names import measure_name
from .contracts import UnsupportedFeatureError


SCALAR_AGGREGATES = frozenset(('count', 'sum', 'avg', 'min', 'max'))


def scalar_aggregate(function, arguments):
    """Render a single aggregate before resolving its argument in the child scope."""
    if function == 'count' and not arguments:
        return 'COUNT(*)'
    if len(arguments) != 1 or not arguments[0].strip():
        raise ValueError(f'{function}() requires one scalar expression')
    value = arguments[0].strip()
    distinct = re.match(r'distinct\b', value, re.I)
    if distinct:
        value = value[distinct.end():].strip()
    if not value or value == '*' or len(split_sql(value.upper(), ' AS ')) != 1:
        raise ValueError(f'{function}() requires one scalar expression')
    modifier = 'DISTINCT ' if distinct else ''
    return f'{function.upper()}({modifier}{column_expression(value)})'


def aggregate_columns(arguments, path):
    result = []
    for argument in arguments:
        parts = split_sql(argument.strip(), ' AS ')
        call = re.fullmatch(r'(\w+)\s*\((.*)\)', parts[0].strip(), re.S)
        if call is None:
            raise ValueError('aggregate requires aggregate function calls')
        function, text = call.groups()
        function = function.lower()
        if function not in ('count', 'sum', 'avg', 'min', 'max', 'join', 'to_json', 'to_xml'):
            raise UnsupportedFeatureError(f'aggregate: {function}() is not available in this release')
        outer_name = parts[1].strip() if len(parts) == 2 else None
        if len(parts) > 2:
            raise ValueError('An aggregate result requires at most one AS')
        if function in ('to_json', 'to_xml'):
            selection = text.strip()
            default = measure_name(path, selection, function.removeprefix('to_'))
            result.append((selection or '*', outer_name, function, default))
            continue
        if function == 'count':
            if text.strip():
                raise UnsupportedFeatureError('aggregate: only count() without arguments is supported')
            result.append(('COUNT(*)', outer_name, None, measure_name(path, '', 'count')))
            continue
        values = split_sql(text)
        if not text.strip():
            raise ValueError(f'{function} requires an expression')
        if function == 'join':
            if len(values) not in (2, 3):
                raise ValueError('join requires an expression, separator and optional placeholder')
            expression = values[0].strip()
            default = measure_name(path, expression, 'join')
            expression = column_expression(expression)
            placeholder = values[2] if len(values) == 3 else "''"
            # Normalize each row before aggregation, retaining its position.
            columns = (f"COALESCE(NULLIF(CAST({expression} AS text), ''), {placeholder}) AS value,"
                       f'{values[1]} AS separator')
            result.append((columns, outer_name, 'join', default))
            continue
        if outer_name and len(values) != 1:
            raise ValueError('Use AS on each argument of a multiple-column aggregate')
        for value in values:
            parts = split_sql(value.strip(), ' AS ')
            expression = parts[0].strip()
            if not expression or len(parts) > 2 or (len(parts) == 2 and outer_name):
                raise ValueError('An aggregate argument requires an expression and at most one AS')
            name = (parts[1].strip() if len(parts) == 2 else outer_name)
            default = measure_name(path, expression, function)
            expression = column_expression(expression)
            result.append((f'{function.upper()}({expression})', name, None, default))
    if not result:
        raise ValueError('aggregate requires at least one aggregate')
    return result


def column_expression(expression):
    # The agreed bare-column shorthand, not a second SQL expression parser.
    if re.fullmatch(r'[a-zA-Z_]\w*', expression) and expression.upper() != 'NULL':
        return '$' + expression
    return expression
