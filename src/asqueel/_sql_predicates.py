"""Identify SQL predicates before adapter-specific value rendering."""

import re

# Classify the outer expression only. Parentheses of functions, subselects
# and CASE branches may contain predicates without producing a predicate.
VALUE_TOKEN = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\[(?:\]\]|[^\]])*\]"
    r"|(?P<exists>\x00exists\d+\x00)|(?P<comment>--[^\r\n]*|/\*[\s\S]*?\*/)|[:@]\w+|\w+|\S"
)
# Only PostgreSQL treats pgvector's cosine distance as a scalar here.
# MySQL uses the same spelling for null-safe equality.
_POSTGRES_TOKEN = re.compile(r'<=>|' + VALUE_TOKEN.pattern)
_PREDICATES = {'=', '<', '>', 'IS', 'IN', 'LIKE', 'ILIKE', 'BETWEEN',
               'EXISTS', 'NOT', 'AND', 'OR', 'CONTAINS', 'FREETEXT'}


def is_predicate(expression):
    return expression_dtype(expression) == 'B'


def expression_dtype(expression, dialect=''):
    """Infer only an outer predicate or a PostgreSQL cosine distance."""
    pattern = _POSTGRES_TOKEN if dialect == 'postgres' else VALUE_TOKEN
    groups = [[]]
    cases = 0
    for match in pattern.finditer(expression):
        if match.lastgroup == 'comment':
            continue
        token = 'EXISTS' if match.lastgroup == 'exists' else match[0].upper()
        if token == 'CASE':
            cases += 1
        if cases:
            if token == 'END':
                cases -= 1
                if not cases:
                    groups[-1].append('value')
            continue
        if token == '(':
            groups.append([])
        elif token == ')' and len(groups) > 1:
            inner = groups.pop()
            groups[-1].append(_group_kind(inner))
        else:
            groups[-1].append(token)
    return {'predicate': 'B', 'distance': 'R'}.get(_group_kind(groups[0]))


def _group_kind(tokens):
    if tokens[:1] in (['SELECT'], ['WITH']):
        return 'value'
    if tokens == ['predicate'] or not _PREDICATES.isdisjoint(tokens):
        return 'predicate'
    if tokens == ['distance'] or ('<=>' in tokens and 'AS' not in tokens):
        return 'distance'
    return 'value'
