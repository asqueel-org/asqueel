"""Plan a parent-only page before computing projection-only correlations."""

from dataclasses import replace
import re

from .sql_compiled_query import SqlCompiledQuery


def inherited_page(ctx, plan):
    """Cap a transparent chain at LIMIT + OFFSET, leaving its final page intact.

    Only forward unmodified fields. Resolve the outer sort by output name
    against the leaf projection, including aliases. Require a unique tie break.
    """
    for scope in ctx.outer_scopes:
        columns = scope.get("columns", "*")
        if not isinstance(columns, str) or not re.fullmatch(r"\*|\$\w+(?:\s*,\s*\$\w+)*", columns):
            return None
        if any(scope.get(k) for k in ("where", "distinct", "group_by", "having", "for_update")):
            return None
    pages = [s for s in ctx.outer_scopes if s.get("limit") or s.get("offset")]
    if len(pages) != 1 or ctx.table.pkey not in ctx.table.columns:
        return None
    scope = pages[0]
    limit, offset = scope.get("limit"), scope.get("offset") or 0
    if type(limit) is not int or limit <= 0 or type(offset) is not int or offset < 0:
        return None
    if limit + offset > 2**63 - 1:
        return None
    fields = {}
    for item in plan.columns.split(","):
        field = re.fullmatch(r'("\w+"\."\w+") AS "(\w+)"', item.strip())
        if field:
            fields[field[2]] = field[1]
    order = []
    keys = []
    ordering = scope.get("order_by")
    if not isinstance(ordering, str):
        return None
    for item in ordering.split(","):
        match = re.fullmatch(
            r"\$(\w+)((?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?)", item.strip(), re.I
        )
        if not match or match[1] not in fields:
            return None
        keys.append(fields[match[1]])
        order.append(keys[-1] + match[2])
    if ctx.field(ctx.table, ctx.basealias, ctx.table.pkey) not in keys:
        return None
    return parent_page(ctx, replace(plan, order_by=", ".join(order), limit=limit + offset))


def parent_page(ctx, plan):
    """Return a separate SELECT only when the page is independent of every deferred join.

    Check the resolved clauses before expanding correlation tokens. In particular a
    projection containing a set-returning function can change the number of rows.
    """
    if (
        ctx.parent is not None
        or not (plan.limit or plan.offset)
        or not plan.order_by
        or plan.group_by
        or plan.having
        or plan.distinct
        or plan.for_update
    ):
        return None
    base = re.escape(ctx.adapter.adaptSqlName(plan.maintable_as))
    column = rf'{base}\."\w+"'
    sort = rf"{column}(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?"
    if not all(re.fullmatch(sort, item.strip(), re.I) for item in plan.order_by.split(",")):
        return None
    # Keep policies and public placeholders in the same scope as the base table.
    # Do not move predicates containing a subquery, function or relation reference.
    if plan.where:
        test = rf"{column}\s*(?:[=<>]+\s*(?::\w+|-?\d+)|IS (?:NOT )?NULL)"
        if not re.fullmatch(rf"[ (]*{test}[ )]*(?:AND[ (]*{test}[ )]*)*", plan.where):
            return None

    # Only ordinary left lookups by a declared physical primary key are at most
    # one-to-one. The left operand must be a field of this parent or its top-1.
    top = r"\x00top\d+\x00"
    for join in plan.joins:
        if not any(
            re.fullmatch(
                rf"LEFT JOIN {re.escape(target)} ON [ (]*(?:{column}|{top})[ )]*={re.escape(pk)}\)",
                join,
            )
            for target, pk in ctx.page_lookups.items()
        ):
            return None

    token = r"\x00(?:measure|winner|top)\d+\x00"
    projection = rf'[ (]*(?:"\w+"\."\w+"|{token})[ )]* AS (?:"\w+"|\w+)'
    if not all(re.fullmatch(projection, item.strip()) for item in plan.columns.split(",")):
        return None

    # The outer SELECT needs both projected fields and hidden keys used by
    # ordering, correlations and joins. Avoid SELECT * (column permissions).
    parents = [m.source.parent for m in ctx.measures.values()]
    parents.extend(t.source.parent for t in ctx.grouped_tops)
    if not all(re.fullmatch(column, key) for key in parents):
        return None
    text = " ".join((plan.columns, plan.order_by, *plan.joins, *parents))
    fields = dict.fromkeys(re.findall(column, text))
    return SqlCompiledQuery(
        plan.maintable,
        maintable_as=plan.maintable_as,
        columns=", ".join(fields),
        where=plan.where,
        order_by=plan.order_by,
        limit=plan.limit,
        offset=plan.offset,
    )
