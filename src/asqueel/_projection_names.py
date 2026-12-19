"""Public result names, independent of compiler tokens and SQL table aliases."""
import re

# Defer the error until the complete projection (including an outer AS) is known.
REQUIRES_ALIAS = object()
_SIMPLE_ARGUMENT = re.compile(r'(?:\$?[^\W\d]\w*|(?:@\w+\.)+\w+)')


def path_name(path):
    return path.replace('.@', '@').replace('@', '_at_').replace('.', '_')


def value_name(expr):
    """Describe a measure without copying literal values or input parameters."""
    if not expr or expr == '*':
        return ''
    if re.fullmatch(r'\w+', expr):
        return expr
    fields = re.findall(r'\$(\w+)|(@\w+(?:\.@?\w+)*)', re.sub(r"'(?:''|[^'])*'", '', expr))
    return '_'.join(field or path_name(path).lstrip('_') for field, path in fields)


def measure_name(path, expr, operation):
    expr = expr.strip()
    if (operation.lower() not in ('json', 'xml') and expr not in ('', '*')
            and (expr.upper() == 'NULL' or not _SIMPLE_ARGUMENT.fullmatch(expr))):
        return REQUIRES_ALIAS
    value = value_name(expr)
    return path_name(path) + ('_' + value if value else '') + '_' + operation.lower()


def choice_name(path, choice):
    name = path_name(path)
    for edge, spec in choice.steps:
        if edge:
            name += path_name(edge)
        name += '_at' if spec.operator == '@' else path_name(spec.operator)
        if spec.query:
            name += '_query'
            if spec.query.get('table'):
                name += '_' + path_name(spec.query['table'])
            if spec.query.get('group_by'):
                name += '_' + value_name(spec.query['group_by'])
        if spec.table:
            name += '_' + path_name(spec.table)
        if spec.condition and (fields := value_name(spec.condition)):
            name += '_' + fields
        default = {'@max': 'DESC', '@min': 'ASC'}.get(spec.operator)
        for expr, direction in spec.order:
            name += '_' + value_name(expr)
            if direction != default:
                name += '_' + direction.lower()
    if choice.aggregate:
        function, _, expr = choice.aggregate.partition('(')
        measure = measure_name(choice.field, expr[:-1], function)
        return REQUIRES_ALIAS if measure is REQUIRES_ALIAS else name + measure
    return name + ('' if choice.field.startswith('@') else '_') + path_name(choice.field)


def compact_names(names, reserved):
    """Allocate suffixes in full-name order, reserving short and explicit names first."""
    used = {name.casefold() for name in reserved}
    result = {}
    counters = {}
    for name in sorted(names):
        prefix = name.encode('utf-8')[:60].decode('utf-8', errors='ignore')
        key = prefix.casefold()
        for number in range(counters.get(key, 0) + 1, 256):
            candidate = f'{prefix}_{number:02x}'
            if candidate.casefold() not in used:
                used.add(candidate.casefold())
                result[name] = candidate
                counters[key] = number
                break
        else:
            raise ValueError(f'No free suffix for {prefix!r}. Use an explicit AS alias')
    return result
