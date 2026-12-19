"""PostgreSQL read plans: the base compiler with the SQL forms that PostgreSQL adds or changes."""

from collections import defaultdict
import re

from ._postgres_correlations import measure_for, full_scan, grouped_top, dependent_aggregate
from ._postgres_scalars import PostgresScalarRegistry, correlated_scalar
from ._subquery_registry import reuse_projected_order, simple_projection
from ._postgres_page import inherited_page, parent_page
from .compiler import QueryCompiler, _TreeContext


class _PostgresContext(_TreeContext):
    registry_class = PostgresScalarRegistry
    # Tests and the benchmark can keep the scalar subqueries without changing the query API.
    share_aggregates = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.extended_measures = getattr(self.compiler, "extended_measures", PostgresQueryCompiler.extended_measures)
        self.share_grouped_top = getattr(self.compiler, "share_grouped_top", PostgresQueryCompiler.share_grouped_top)
        self.collect_page_lookups = False
        self.keep_scalar_projection = False
        self.outer_scopes = ()
        self.outer_filter = False
        self.page_lookups = {}
        self.share_exists = self.extended_measures or self.share_grouped_top
        self.scalar_candidate = False
        self.measures = {}
        self.nested_measure = None
        self.grouped_tops = {}
        self.top_aggregates = {}
        self.top_scalars = {}

    def _get_relation_alias(self, node, basealias, path):
        alias = super()._get_relation_alias(node, basealias, path)
        if self.collect_page_lookups:
            edge = node.attr["joiner"]
            target = edge["one_relation"] if edge["mode"] == "O" else edge["many_relation"]
            table = self.model.table(target)
            key = target.split(".")[-1]
            origin = edge["many_relation"] if edge["mode"] == "O" else edge["one_relation"]
            source = self.model.table(origin)
            name = origin.split(".")[-1]
            local = source.virtual_columns.get(name) or source.columns.get(name)
            # A floating-point comparison can match multiple distinct bigint keys.
            integers = {"I", "L", "serial", "serial4", "serial8"}
            if (
                key == table.pkey and key in table.columns and local is not None
                and (local.dtype == table.columns[key].dtype
                     or {local.dtype, table.columns[key].dtype} <= integers)
            ):
                target_sql = f"{self.sql_fullname(table)} AS {self.adapter.adaptSqlName(alias)}"
                self.page_lookups[target_sql] = self.field(table, alias, key)
        return alias

    def share_table_measures(self, curr, path):
        # Keep a single scalar deferred so PostgreSQL can evaluate it after LIMIT.
        if not self.share_aggregates:
            return False
        measures = (item for item in self._many_columns.values()
                    if item["curr"] is curr and item["path"] == path
                    and isinstance(item["expression"], str)
                    and not item.get("aggregate") and "predicate" not in item)
        return next(measures, None) is not None and next(measures, None) is not None

    def child_expression(
        self,
        plan,
        child,
        owner,
        alias,
        correlation,
        columns,
        aggregate,
        exists,
        row_alias,
        cast,
        *,
        many_source=None,
        grouping=None,
        ordering=None,
    ):
        if self.share_aggregates and aggregate is None and not exists and not cast:
            measure = measure_for(
                self, plan, child, owner, alias, correlation, columns, many_source
            )
            if measure is not None:
                # NUL is unavailable in PostgreSQL query text. Use a unique token
                # across nested levels, including references to an outer measure.
                token = f"\x00measure{next(self.subquery_ids)}\x00"
                self.measures[token] = measure
                return token
        if (
            self.share_grouped_top
            and aggregate is None
            and not exists
            and not cast
            and alias == self.basealias
            and correlation
        ):
            top = grouped_top(self, plan, child, correlation, columns, grouping, ordering)
            if top:
                if top not in self.grouped_tops:
                    token = f"\x00top{next(self.subquery_ids)}\x00"
                    self.grouped_tops[top] = token
                    self.top_scalars[token] = plan
                return self.grouped_tops[top]
            dependency = dependent_aggregate(plan, child, columns, self.grouped_tops, correlation)
            if dependency:
                token = f"\x00winner{next(self.subquery_ids)}\x00"
                self.top_aggregates[token] = dependency
                self.top_scalars[token] = plan
                return token
        expression = super().child_expression(
            plan, child, owner, alias, correlation, columns, aggregate, exists, row_alias, cast
        )

        if (
            child.scalar_candidate and not aggregate and not exists and not cast
            and correlation and alias == self.basealias and "\x00" not in expression
        ):
            return self.scalars.register(self, expression)
        return expression

    def finalize_subqueries(self, plan):
        if (self.extended_measures or self.share_grouped_top) and (self.parent or self.scalars.expressions):
            simple = simple_projection(plan)
            self.scalar_candidate = bool(self.parent and simple and correlated_scalar(self, plan))
            if self.scalars.expressions:
                outer_page = any(s.get("limit") or s.get("offset") for s in self.outer_scopes)
                self.scalars.render(self, plan, simple and not outer_page and not self.outer_filter)

    def select_plan(
        self, columns="*", where=None, order_by=None, limit=None, offset=None, **kwargs
    ):
        outer_page = any(s.get("limit") or s.get("offset") for s in self.outer_scopes)
        self.collect_page_lookups = bool(
            (limit or offset or outer_page)
            and (self.extended_measures or self.share_grouped_top)
            and self.parent is None
        )
        plan = super().select_plan(columns, where, order_by, limit, offset, **kwargs)
        page = None
        joins = len(plan.joins)
        if self.collect_page_lookups and (self.measures or self.grouped_tops):
            if limit or offset:
                page = parent_page(self, plan)
            elif outer_page:
                page = inherited_page(self, plan)
            # If we cannot separate a page, let PostgreSQL defer scalar
            # projections past its sort. Only share work already required
            # to determine the page (e.g. rankings ordered by a measure).
            self.keep_scalar_projection = page is None
        # A scalar fallback for an independent top would introduce a SELECT
        # and unnecessarily disable the aggregate proof. Top plans admitted by
        # grouped_top/dependent_aggregate cannot reference a measure token.
        # A filter in a consuming SELECT may narrow the parent set even
        # when this SELECT has no WHERE of its own.
        self.prefer_correlated = page is not None or self.outer_filter
        if self.measures:
            # Preserve the proof before expanding the inner token into SQL.
            if self.parent and self.extended_measures:
                nested = re.fullmatch(
                    r'(SUM|AVG|MIN|MAX|COUNT)\((?:DISTINCT )?(\x00measure\d+\x00)\)(?: AS "\w+")?',
                    plan.columns.strip(),
                )
                if nested and nested[2] in self.measures:
                    self.nested_measure = nested[1]
            self._render_measures(plan)
        if self.grouped_tops:
            self._render_grouped_tops(plan)
        if self.measures or self.grouped_tops:
            # Keep measure references visible until page and join selection is complete.
            reuse_projected_order(plan, self.bindings)
        if page and len(plan.joins) > joins:
            # Render with LIMIT still visible to both strategy selectors. Keep
            # ORDER BY outside too: joins need not preserve the page's order.
            plan.maintable = f"({page.get_sqltext(self.adapter)})"
            plan.where = ""
            plan.limit = plan.offset = None
        return plan

    def _render_grouped_tops(self, plan):
        clauses = ("columns", "where", "group_by", "having", "order_by")
        uses = " ".join([*(getattr(plan, name) for name in clauses), *plan.joins])
        unsafe = (
            plan.group_by
            or plan.having
            or plan.for_update
            or re.search(
                r"\b(?:EXISTS|ARRAY|ALL|ANY|SOME|OVER|CASE)\b|'|--|/\*|\$(?:\w+)?\$", uses, re.I
            )
        )
        sources = []
        replacements = {}
        # Separate rankings over a broad parent set can each use a parallel aggregate.
        broad = (
            not self.prefer_correlated
            and not plan.where
            and plan.limit is None
            and plan.offset is None
            and not plan.distinct
            and len(self.grouped_tops) > 1
        )
        for top, token in self.grouped_tops.items():
            extras = {}
            dependents = {
                t: agg for t, (key, agg) in self.top_aggregates.items() if key == token and t in uses
            }
            if self.keep_scalar_projection and token not in plan.order_by:
                continue
            if unsafe or token not in plan.columns or uses.count(token) + len(dependents) < 2:
                continue
            prefix = self._allocate_alias(("top", top))
            alias = self.adapter.adaptSqlName(prefix)
            for t, aggregate in dependents.items():
                if not aggregate.can_project(top):
                    continue
                name = extras.setdefault(aggregate.expression, f"{prefix}_m{len(extras)}")
                replacements[t] = f"({aggregate.reference(alias, name)})"
            grouped = broad and top.source.groupable and bool(top.joins)
            sql = top.render(self.adapter, extras, grouped, prefix)
            if grouped:
                sources.append(
                    f"LEFT JOIN ({sql}) AS {alias} ON {alias}.{prefix}_k={top.source.parent}"
                )
            else:
                sources.append(f"LEFT JOIN LATERAL ({sql}) AS {alias} ON true")
            replacements[token] = f"({alias}.{prefix}_chosen)"
        # Restore dependent scalar subqueries before expanding the tokens they contain.
        for token, scalar in reversed(self.top_scalars.items()):
            replacement = replacements.get(token)
            if replacement is None:
                replacement = f" ( {scalar.get_sqltext(self.adapter)} ) "
            for name in clauses:
                setattr(plan, name, getattr(plan, name).replace(token, replacement))
            plan.joins = [join.replace(token, replacement) for join in plan.joins]
        plan.joins[:0] = sources

    def _render_measures(self, plan):
        """Collect compatible measures before choosing a correlated or grouped join.

        An aggregate used once keeps its scalar subquery. So do all aggregates of
        a plan with GROUP BY, HAVING, FOR UPDATE or SQL that the proof cannot read.
        """
        clauses = ("columns", "where", "group_by", "having", "order_by")
        uses = " ".join(getattr(plan, name) for name in clauses)
        groups = defaultdict(list)
        replacements = {}
        for token, m in self.measures.items():
            if token in uses:
                groups[m.source, m.threshold].append((token, m))
        # A scalar enclosed in EXISTS must remain a SELECT. A measure used in JOIN ON
        # cannot depend on a join introduced later in the same FROM. Keep both conservative.
        if not (
            plan.group_by
            or plan.having
            or plan.for_update
            or re.search(
                r"\b(?:EXISTS|ARRAY|ALL|ANY|SOME|SELECT|FROM|OVER|CASE)\b|\x27|--|/\*|\$(?:\w+)?\$",
                uses,
                re.I,
            )
            or any("\x00measure" in join for join in plan.joins)
        ):
            for items in groups.values():
                if self.keep_scalar_projection and not any(t in plan.order_by for t, _ in items):
                    continue
                if sum(uses.count(token) for token, _ in items) >= 2:
                    self._join_measures(plan, items, replacements)
        for token, measure in self.measures.items():
            if token not in replacements:
                # Dependencies are registered before their consumers.
                sql = self._replace_measures(measure.plan.get_sqltext(self.adapter), replacements)
                replacements[token] = f" ( {sql} ) "
        for attr in clauses:
            setattr(plan, attr, self._replace_measures(getattr(plan, attr), replacements))
        plan.joins = [self._replace_measures(join, replacements) for join in plan.joins]

    @staticmethod
    def _replace_measures(clause, replacements):
        return re.sub("\x00measure[0-9]+\x00", lambda m: replacements.get(m[0], m[0]), clause)

    def _join_measures(self, plan, items, replacements):
        # An aggregate without GROUP BY returns one row also for a parent without
        # children: COUNT(*) gives 0 and SUM gives NULL, as the scalar subquery does.
        quote = self.adapter.adaptSqlName
        first = items[0][1]
        source = first.source
        grouped = (
            self.extended_measures
            and source.groupable
            and not self.prefer_correlated
            and full_scan(plan, [t for t, _ in items])
        )
        prefix = self._allocate_alias(("measure", source, first.threshold))
        alias = quote(prefix)
        columns = {}
        for token, m in items:
            key = (m.function, m.expression, m.filters)
            _, output = columns.setdefault(
                key, (m.projection(), quote(f"{prefix}_m{len(columns)}"))
            )
            result = f"{alias}.{output}"
            if grouped and m.function in ("count", "zero"):
                result = f"COALESCE({result}, 0)"
            replacements[token] = f"({result})"
        projected = ", ".join(f"{expr} AS {name}" for expr, name in columns.values())
        table = f"{source.table} AS {quote(source.alias)}"
        relation = table
        conditions = []
        if grouped or source.predicates:
            conditions.append(source.restriction(grouped))
        elif not grouped:
            # Keep the original predicate verbatim on the established scalar-measure path.
            if first.threshold or first.filters:
                conditions.append(f"({source.equality})")
            else:
                conditions.append(first.plan.where)
        if first.threshold:
            field, expression = first.threshold
            limits = quote(self._allocate_alias(("threshold", source, first.threshold)))
            if grouped:
                relation += (
                    f" JOIN (SELECT {source.foreign} AS k, {expression} AS threshold "
                    f"FROM {table} WHERE {source.foreign} IS NOT NULL GROUP BY {source.foreign}) AS {limits} "
                    f"ON {limits}.k={source.foreign}"
                )
            else:
                relation += (
                    f" CROSS JOIN (SELECT {expression} AS threshold FROM {table} "
                    f"WHERE {source.equality}) AS {limits}"
                )
            conditions.append(f"{field} > {limits}.threshold")
        if conditions:
            relation += " WHERE " + " AND ".join(conditions)
        # A pushed-down HAVING duplicates a nested SubPlan for filtering
        # and projection. Keep that predicate outside the aggregate.
        barrier = " OFFSET 0" if any(m.nested and t in plan.where for t, m in items) else ""
        if grouped:
            plan.joins.append(
                f"LEFT JOIN (SELECT {source.foreign} AS {prefix}_k, {projected} FROM {relation} "
                f"GROUP BY {source.foreign}{barrier}) AS {alias} ON {alias}.{prefix}_k={source.parent}"
            )
        else:
            plan.joins.append(
                f"LEFT JOIN LATERAL (SELECT {projected} FROM {relation}{barrier}) AS {alias} ON true"
            )


class PostgresQueryCompiler(QueryCompiler):
    """The query compiler of a PostgreSQL database; its adapter selects it.

    It keeps the algorithm of :class:`~asqueel.compiler.QueryCompiler` and
    changes only the SQL that PostgreSQL writes in another form:

    - ``set_operand()`` encloses a set operation branch in parentheses;
    - ``output_name()`` folds an unquoted output name to lowercase;
    - ``max_name_length`` is 63 bytes;
    - correlated aggregates that the outer query uses two or more times on the
      same correlation share one ``LEFT JOIN LATERAL``.
    """

    # Override on a session's compiler before compiling a new statement.
    extended_measures = True
    share_grouped_top = True
    context_class = _PostgresContext
    # PostgreSQL truncates longer identifiers.
    max_name_length = 63

    def output_name(self, name):
        # PostgreSQL folds unquoted output names before the outer SELECT sees them.
        return name.lower()

    def set_operand(self, sql):
        return f"({sql})"
