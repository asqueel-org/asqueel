"""Share repeated scalar projections within a single PostgreSQL SELECT."""

import re

from ._legacy_sql import split_sql
from ._sql_parameters import parameter_matches


_FIELD = r'"\w+"\."\w+"'
_TOKEN = re.compile(r'\x00(?:scalar|exists)\d+\x00')
_COMPARISON = rf"{_FIELD}\s*(?:[<>]=?|=|<>)\s*(?:{_FIELD}|:\w+|-?\d+(?:\.\d+)?|'\d{{4}}-\d{{2}}-\d{{2}}')"
_PREDICATE = re.compile(rf'(?:{_COMPARISON}|{_FIELD}\s+IS\s+(?:NOT\s+)?NULL)', re.I)
_EXISTS = re.compile(r'(NOT\s+)?(\x00exists\d+\x00)', re.I)
# Check the projection before expanding tokens. Only field references, approved
# children and ordinary arithmetic are unconditional here (no CASE, COALESCE,
# volatile functions, aggregates, set-returning expressions or raw subqueries).
_PROJECTION = re.compile(
    rf'(?:{_FIELD}|\x00(?:measure|top|sum|scalar|exists)\d+\x00|(?i:NOT)\s+|[\s()+*\d-])+'
    r' AS (?:"\w+"|\w+)'
)
_CLAUSES = ("columns", "where", "group_by", "having", "order_by")


def simple_projection(plan):
    return not (
        plan.joins or plan.distinct or plan.group_by or plan.having or plan.for_update
        or plan.limit is not None or plan.offset is not None
        or "--" in plan.columns
    ) and all(_PROJECTION.fullmatch(c.strip()) for c in plan.columns.split(","))


def correlated_scalar(ctx, plan):
    """Only direct physical correlations with optional bound child filters."""
    child = re.escape(ctx.adapter.adaptSqlName(ctx.basealias))
    parent = re.escape(ctx.adapter.adaptSqlName(ctx.parent.basealias))
    return not plan.order_by and bool(re.fullmatch(
        rf'\({child}\."\w+"\s*=\s*{parent}\."\w+"'
        rf'(?: AND {child}\."\w+"\s*(?:[<>]=?|=|<>)\s*:\w+)*\)', plan.where
    ))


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
    terms = list(_conjuncts(plan.where))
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
            known[match[2]] = '(FALSE::boolean)' if match[1] else '(TRUE::boolean)'
        elif not _PREDICATE.fullmatch(term):
            return {}
    return known


def _order_by_projected_exists(plan):
    """Use a SELECT position only for an entire, identical boolean sort key."""
    if "\x00exists" not in plan.order_by or "\x00exists" not in plan.columns:
        return
    # Positions avoid collisions with table fields and output aliases. Do not
    # guess the width of expressions without complete projection metadata.
    if not plan.result_columns:
        return
    columns = split_sql(plan.columns)
    if len(columns) != len(plan.result_columns):
        return
    positions = {}
    for index, column in enumerate(columns, 1):
        atom = split_sql(column, " AS ")[0].strip()
        match = _EXISTS.fullmatch(atom)
        if match:
            positions.setdefault((match[2], bool(match[1])), index)
    if not positions:
        return
    terms = split_sql(plan.order_by)
    for i, term in enumerate(terms):
        match = re.fullmatch(
            _EXISTS.pattern + r"((?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?)",
            term.strip(), re.I,
        )
        if match:
            index = positions.get((match[2], bool(match[1])))
            if index:
                terms[i] = str(index) + match[3]
    plan.order_by = ",".join(terms)


def scalar_key(sql, bindings):
    """Retain the complete resolved correlation and typed binding identities."""
    parts = []
    pos = 0
    for match in parameter_matches(sql):
        parts.extend((sql[pos:match.start()], bindings.identity(match['parameter'])))
        pos = match.end()
    parts.append(sql[pos:])
    return tuple(parts)


class ScalarRegistry:
    def __init__(self):
        self.by_key = {}
        self.expressions = {}

    def register(self, ctx, sql, *, exists=False):
        key = scalar_key(sql, ctx.bindings)
        if key not in self.by_key:
            kind = "exists" if exists else "scalar"
            token = f"\x00{kind}{next(ctx.measure_ids)}\x00"
            self.by_key[key] = token
            self.expressions[token] = sql
        return self.by_key[key]

    def render(self, ctx, plan, eligible):
        # Leave WHERE intact so PostgreSQL can still choose a semi/anti join.
        if "\x00exists" in plan.where and not (plan.group_by or plan.having):
            for token, value in _known_exists(plan.where).items():
                if token in self.expressions:
                    plan.columns = plan.columns.replace(token, value)
                    plan.order_by = plan.order_by.replace(token, value)
        _order_by_projected_exists(plan)
        replacements = self.expressions.copy()
        # References in EXISTS, ON and other clauses may require a SELECT.
        # Never turn such a reference into a value from a lateral join.
        if eligible and not any(_TOKEN.search(getattr(plan, name)) for name in _CLAUSES[1:]):
            for token, sql in self.expressions.items():
                if plan.columns.count(token) < 2:
                    continue
                prefix = ctx._allocate_alias(("scalar", token))
                quote = ctx.adapter.adaptSqlName
                alias, column = quote(prefix), quote(prefix + "_v")
                # The scalar subquery still enforces zero rows -> NULL and
                # multiple rows -> cardinality error. OFFSET 0 prevents pull-up
                # from duplicating the expression at every reference.
                plan.joins.append(
                    f"LEFT JOIN LATERAL (SELECT {sql} AS {column} OFFSET 0) AS {alias} ON true"
                )
                replacements[token] = f"({alias}.{column})"

        def expand(text):
            return _TOKEN.sub(lambda m: replacements.get(m[0], m[0]), text)

        for attr in _CLAUSES:
            setattr(plan, attr, expand(getattr(plan, attr)))
        plan.joins = [expand(join) for join in plan.joins]
