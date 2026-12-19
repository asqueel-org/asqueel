"""Identify SQL predicates before adapter-specific value rendering."""

import re

# Classify the outer expression only. Parentheses of functions, subselects
# and CASE branches may contain predicates without producing a predicate.
VALUE_TOKEN = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\[(?:\]\]|[^\]])*\]"
    r"|(?P<exists>\x00exists\d+\x00)|(?P<comment>--[^\r\n]*|/\*[\s\S]*?\*/)|[:@]\w+|\w+|\S"
)
_PREDICATES = {'=', '<', '>', 'IS', 'IN', 'LIKE', 'ILIKE', 'BETWEEN',
               'EXISTS', 'NOT', 'AND', 'OR', 'CONTAINS', 'FREETEXT'}


def is_predicate(expression):
    """Track operators in each group, propagating only a fully wrapped predicate."""
    groups = [[]]
    cases = 0
    for match in VALUE_TOKEN.finditer(expression):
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
            groups[-1].append('predicate' if _predicate_group(inner) else 'value')
        else:
            groups[-1].append(token)
    return _predicate_group(groups[0])


def _predicate_group(tokens):
    return (tokens == ['predicate'] or
            (tokens[:1] not in (['SELECT'], ['WITH']) and not _PREDICATES.isdisjoint(tokens)))
