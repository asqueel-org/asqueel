"""Recognize correlated subqueries within one SELECT and resolve their uses by clause."""

import re

from ._legacy_sql import split_sql
from ._sql_parameters import parameter_matches
from .sql_compiled_query import SqlCompiledQuery


_FIELD = r'"\w+"\."\w+"'
_TOKEN = re.compile(r'\x00(?:scalar|exists)\d+\x00')
_COMPARISON = rf"{_FIELD}\s*(?:[<>]=?|=|<>)\s*(?:{_FIELD}|:\w+|-?\d+(?:\.\d+)?|'\d{{4}}-\d{{2}}-\d{{2}}')"
_PREDICATE = re.compile(rf'(?:{_COMPARISON}|{_FIELD}\s+IS\s+(?:NOT\s+)?NULL)', re.I)
_EXISTS = re.compile(r'(NOT\s+)?(\x00exists\d+\x00)', re.I)
# Check the projection before expanding tokens. Only field references, approved
# children and ordinary arithmetic are unconditional here (no CASE, COALESCE,
# volatile functions, aggregates, set-returning expressions or raw subqueries).
_PROJECTION = re.compile(
    rf'(?:{_FIELD}|\x00(?:measure|top|winner|scalar|exists)\d+\x00|(?i:NOT)\s+|[\s()+*\d-])+'
    r' AS (?:"\w+"|\w+)'
)
_CLAUSES = ("columns", "where", "group_by", "having", "order_by")


def simple_projection(plan):
    return not (
        plan.joins or plan.distinct or plan.group_by or plan.having or plan.for_update
        or plan.limit is not None or plan.offset is not None
        or "--" in plan.columns
    ) and all(_PROJECTION.fullmatch(c.strip()) for c in plan.columns.split(","))


def _conjuncts(where):
    # Only accept a conjunction of atomic comparisons and [NOT] EXISTS.
    # Parentheses may group ANDs. A surrounding NOT, OR or function must
    # never turn a conditional match into a fact about every surviving row.
    for term in re.split(r'\bAND\b', where, flags=re.I):
        yield term.strip(' ()\t\n\r')


def reusable_exists(child, plan):
    """Keep arbitrary expressions (including volatile functions) inline."""
    if not simple_projection(plan) or plan.order_by:
        return False
    parent = re.escape(child.adapter.adaptSqlName(child.parent.basealias))
    base = re.escape(child.adapter.adaptSqlName(child.basealias))
    correlation = rf'{base}\."\w+"\s*=\s*{parent}\."\w+"'
    # A virtual relation wraps each var_* expression in parentheses. Accept
    # a single parent field there, leaving computed expressions opaque.
    where = re.sub(rf'([=<>])\s*\(\s*({parent}\."\w+")\s*\)', r'\1\2', plan.where)
    terms = list(_conjuncts(where))
    return (any(re.fullmatch(correlation, term) for term in terms)
            and all(_PREDICATE.fullmatch(term) for term in terms))


def _known_exists(where):
    # A formula column wraps its result in parentheses. Unwrap only a
    # complete atom before splitting AND, preserving NOT (a AND b).
    where = re.sub(r'\(\s*(\x00exists\d+\x00)\s*\)', r' \1 ', where)
    known = {}
    for term in _conjuncts(where):
        match = _EXISTS.fullmatch(term)
        if match:
            known[match[2]] = not match[1]
        elif not _PREDICATE.fullmatch(term):
            return {}
    return known


def scalar_key(sql, bindings):
    """Retain the complete resolved correlation and typed binding identities."""
    parts = []
    pos = 0
    for match in parameter_matches(sql, bindings.dialect):
        parts.extend((sql[pos:match.start()], bindings.identity(match['parameter'])))
        pos = match.end()
    parts.append(sql[pos:])
    return tuple(parts)


# Only a whole predicate, possibly negated or wrapped by a formula, can
# become a result value. A predicate inside CASE WHEN stays a predicate.
_SORT = re.compile(r"((?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?)$", re.I)


# Match only resolved fields, registered children and deterministic operations.
# In particular, identical text alone does not make two calls to RANDOM() equal.
_ORDER_TOKEN = re.compile(
    rf"{_FIELD}|{_TOKEN.pattern}|:\w+|'(?:''|[^'])*'|\d+(?:\.\d+)?|"
    r"(?:CASE|WHEN|THEN|ELSE|END|AND|OR|NOT|IS|NULL|TRUE|FALSE|IN|LIKE|BETWEEN|"
    r"COALESCE|NULLIF|ABS|ROUND|LOWER|UPPER|LENGTH|SUM|AVG|MIN|MAX|COUNT|DISTINCT)\b|"
    r"[\s(),+*/%=<>!-]", re.I
)


def reuse_projected_order(plan, bindings):
    """Use a result ordinal for a whole computed sort key in this SELECT."""
    if not plan.order_by or not plan.result_columns or re.fullmatch(_FIELD, plan.order_by):
        return
    terms = split_sql(plan.order_by)
    positions = {}
    for i, term in enumerate(terms):
        item = term.strip()
        suffix = _SORT.search(item)[0]
        expr = item[:len(item) - len(suffix)]
        # Bare EXISTS has its own constant folding and value translation.
        if (re.fullmatch(rf"{_FIELD}|:\w+|\d+", expr) or _atom(expr)
                or '--' in expr or '/*' in expr or _ORDER_TOKEN.sub('', expr)):
            continue
        if not positions:
            columns = split_sql(plan.columns)
            if len(columns) != len(plan.result_columns):
                return
            for index, column in enumerate(columns, 1):
                value = split_sql(column, ' AS ')[0].strip()
                positions.setdefault(scalar_key(value, bindings), index)
        position = positions.get(scalar_key(expr, bindings))
        if position:
            terms[i] = str(position) + suffix
    plan.order_by = ','.join(terms)


def _atom(text):
    text = text.strip()
    while text.startswith('(') and text.endswith(')'):
        text = text[1:-1].strip()
    text = re.sub(r'^NOT\s*\(\s*(\x00exists\d+\x00)\s*\)$', r'NOT \1', text, flags=re.I)
    match = _EXISTS.fullmatch(text)
    if match:
        return match[2], bool(match[1])
    return None


# Consume a complete comparison before looking for AND and OR. Field names,
# public parameters and simple string literals can contain those words.
_FILTER_TOKEN = re.compile(
    rf'{_PREDICATE.pattern}|{_FIELD}\s+(?:NOT\s+)?IN\s+:\w+|'
    rf'{_FIELD}\s+IS\s+(?:NOT\s+)?(?:TRUE|FALSE)|'
    rf"{_FIELD}\s*(?:=|<>|!=)\s*'(?:[\w .-]|'')*'|"
    r'\x00exists\d+\x00|\b(?:AND|OR|NOT)\b|[()]|\s+', re.I
)


def _partition_filter(where):
    """Split only mandatory ANDs. Keep disjunctions and negated groups intact."""
    groups = [[]]
    has_or = False
    pos = 0
    while pos < len(where):
        match = _FILTER_TOKEN.match(where, pos)
        if not match:
            return None
        pos = match.end()
        item = match[0]
        if item.isspace():
            continue
        if item == '(':
            groups.append([])
        elif item == ')':
            if len(groups) == 1:
                return None
            group = groups.pop()
            if 'OR' in group or (groups[-1] and groups[-1][-1] == 'NOT'):
                groups[-1].append('(' + ' '.join(group) + ')')
            else:
                groups[-1].extend(group)
        else:
            if item.upper() in ('AND', 'OR', 'NOT'):
                item = item.upper()
                has_or |= item == 'OR'
            groups[-1].append(item)
    if len(groups) != 1 or not has_or:
        return None
    if 'OR' in groups[0]:
        return '', where
    inside, outside = [], []
    terms = []
    for item in [*groups[0], 'AND']:
        if item == 'AND':
            term = ' '.join(terms)
            (outside if _TOKEN.search(term) else inside).append(term)
            terms = []
        else:
            terms.append(item)
    return ' AND '.join(inside), ' AND '.join(outside)


def _can_forward(plan, flags):
    # Only ordinary fields and the shared tests can cross the new boundary.
    # In particular don't move another subquery, a volatile expression or a
    # projection with an unknown width into a new correlation scope.
    for column in split_sql(plan.columns):
        parts = split_sql(column, ' AS ')
        if len(parts) != 2 or not re.fullmatch(r'"\w+"|\w+', parts[1].strip()):
            return False
        value = parts[0].strip()
        if not re.fullmatch(_FIELD, value):
            atom = _atom(value)
            if not atom or atom[0] not in flags:
                return False
    first_flag = False
    if plan.order_by:
        for index, term in enumerate(split_sql(plan.order_by)):
            value = _SORT.sub('', term.strip())
            if re.fullmatch(_FIELD, value):
                continue
            atom = _atom(value)
            if not atom or atom[0] not in flags:
                return False
            if index == 0:
                first_flag = True
    # An index-ordered page can stop early. A flag-first sort must already
    # evaluate the flag to decide which rows belong on the page.
    return first_flag or not (plan.limit or plan.offset)


def _derive_exists(ctx, plan, positions, replacements):
    """Expose the flags once, with only the parent fields the consumer reads."""
    suffix = ctx.adapter.exists_derived_suffix
    if suffix is None or ctx.parent is not None or ctx.as_source:
        return
    flags = dict.fromkeys(token for token, _ in positions if token in plan.where)
    if not flags or not _can_forward(plan, flags):
        return
    filters = _partition_filter(plan.where)
    if filters is None or any(t not in flags for t in _TOKEN.findall(plan.where)):
        return
    inside, outside = filters
    quote = ctx.adapter.adaptSqlName
    base = quote(plan.maintable_as)
    fields = dict.fromkeys(re.findall(_FIELD, ' '.join((plan.columns, outside, plan.order_by))))
    if any(not field.startswith(base + '.') for field in fields):
        return
    columns = list(fields)
    used = {field.casefold() for field in fields}
    for token in flags:
        name = ctx._allocate_alias(('exists', token)) + '_hit'
        while f'{base}.{quote(name)}'.casefold() in used:
            name += '_'
        columns.append(f'{ctx.adapter.exists_value(replacements[token])} AS {quote(name)}')
        replacements[token] = f'{base}.{quote(name)}'
    inner = SqlCompiledQuery(plan.maintable, maintable_as=plan.maintable_as,
                             columns=', '.join(columns), where=inside)
    plan.maintable = f'({inner.get_sqltext(ctx.adapter)}{suffix})'
    plan.where = outside


class SubqueryRegistry:
    def __init__(self):
        self.by_key = {}
        self.expressions = {}

    def register(self, ctx, sql, *, exists=False, reusable=True):
        # Opaque predicates still need the adapter's value syntax, but two
        # evaluations of a volatile child must have distinct tokens.
        key = (exists, scalar_key(sql, ctx.bindings)) if reusable else None
        if key is not None and key in self.by_key:
            return self.by_key[key]
        kind = "exists" if exists else "scalar"
        token = f"\x00{kind}{next(ctx.subquery_ids)}\x00"
        if key is not None:
            self.by_key[key] = token
        self.expressions[token] = sql
        return token

    def _render_exists(self, ctx, plan, replacements):
        adapter = ctx.adapter
        known = {} if plan.group_by or plan.having else _known_exists(plan.where)
        reusable = set(self.by_key.values())
        columns = split_sql(plan.columns)
        positions = {}
        sources = {}
        disjunction = (not plan.joins
                       and not (plan.group_by or plan.having or plan.for_update or plan.distinct)
                       and re.search(r'\bOR\b', plan.where, re.I))
        allow_source = disjunction and adapter.share_exists_source
        for index, column in enumerate(columns, 1):
            if '\x00exists' not in column:
                continue
            parts = split_sql(column, " AS ")
            atom = _atom(parts[0])
            if not atom or atom[0] not in self.expressions:
                continue
            token, negative = atom
            if token not in reusable:
                parts[0] = adapter.exists_value(parts[0])
            elif token in known:
                parts[0] = adapter.exists_literal(known[token] != negative)
            else:
                positions.setdefault(atom, index)
                # With OR a surviving row can still have a false flag.
                if allow_source and token in plan.where and token not in sources:
                    name = ctx._allocate_alias(("exists", token))
                    join, test, value = adapter.exists_source(name, self.expressions[token])
                    plan.joins.append(join)
                    replacements[token] = test
                    sources[token] = value
                if token in sources and not negative:
                    parts[0] = sources[token]
                else:
                    parts[0] = adapter.exists_value(parts[0])
            columns[index - 1] = ' AS '.join(parts)
        plan.columns = ','.join(columns)

        # Never guess positions through an unknown projection width.
        if len(columns) != len(plan.result_columns):
            positions.clear()
        if positions and disjunction and not sources:
            _derive_exists(ctx, plan, positions, replacements)
        order = []
        for term in split_sql(plan.order_by):
            if '\x00exists' not in term:
                order.append(term)
                continue
            item = term.strip()
            suffix = _SORT.search(item)[0]
            key = item[:len(item) - len(suffix)]
            atom = _atom(key)
            if atom and atom[0] in self.expressions:
                if atom[0] in known and atom[0] in reusable:
                    continue
                if atom in positions:
                    term = str(positions[atom]) + suffix
                else:
                    term = adapter.exists_value(key) + suffix
            order.append(term)
        plan.order_by = ','.join(order)

    def share_projections(self, ctx, plan, replacements):
        """Backend-specific reuse of scalar values that occur only in SELECT."""

    def render(self, ctx, plan, eligible=False):
        replacements = self.expressions.copy()
        if '\x00exists' in plan.columns or '\x00exists' in plan.order_by:
            self._render_exists(ctx, plan, replacements)
        if eligible:
            self.share_projections(ctx, plan, replacements)

        def expand(text):
            return _TOKEN.sub(lambda m: replacements.get(m[0], m[0]), text)

        for attr in _CLAUSES:
            setattr(plan, attr, expand(getattr(plan, attr)))
        plan.joins = [expand(join) for join in plan.joins]
