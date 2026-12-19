"""PostgreSQL-specific scalar candidates and repeated projection lookups."""

import re

from ._subquery_registry import SubqueryRegistry, _CLAUSES, _TOKEN


def correlated_scalar(ctx, plan):
    """Only direct physical correlations with optional bound child filters."""
    child = re.escape(ctx.adapter.adaptSqlName(ctx.basealias))
    parent = re.escape(ctx.adapter.adaptSqlName(ctx.parent.basealias))
    return not plan.order_by and bool(re.fullmatch(
        rf'\({child}\."\w+"\s*=\s*{parent}\."\w+"'
        rf'(?: AND {child}\."\w+"\s*(?:[<>]=?|=|<>)\s*:\w+)*\)', plan.where
    ))


class PostgresScalarRegistry(SubqueryRegistry):
    def share_projections(self, ctx, plan, replacements):
        # References in EXISTS, ON and other clauses may require a SELECT.
        # Never turn such a reference into a value from a lateral join.
        if not any(_TOKEN.search(getattr(plan, name)) for name in _CLAUSES[1:]):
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
