"""PostgreSQL read plans: keep correlation scopes intact until choosing a physical form."""

from collections import defaultdict
from itertools import count
import re

from .compiler import QueryCompiler, _TreeContext


class _PostgresContext(_TreeContext):
    # Tests and the benchmark can force a physical plan without changing the query API.
    aggregate_strategy = "auto"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.measures = {}
        self.measure_ids = (
            self.parent.measure_ids if isinstance(self.parent, _PostgresContext) else count()
        )

    def child_expression(
        self, plan, child, owner, alias, correlation, columns, aggregate, exists, row_alias, cast
    ):
        if aggregate is None and not exists and not cast and self.aggregate_strategy != "scalar":
            measure = self.shareable_measure(plan, child, owner, alias, correlation, columns)
            if measure is not None:
                # NUL is unavailable in PostgreSQL query text. Use a unique token
                # across nested levels, including references to an outer measure.
                token = f"\x00measure{next(self.measure_ids)}\x00"
                self.measures[token] = measure
                return token
        return super().child_expression(
            plan, child, owner, alias, correlation, columns, aggregate, exists, row_alias, cast
        )

    def select_plan(self, *args, **kwargs):
        plan = super().select_plan(*args, **kwargs)
        if self.measures:
            self._render_measures(plan)
        return plan

    def _render_measures(self, plan):
        clauses = ("columns", "where", "group_by", "having", "order_by")
        uses = " ".join(getattr(plan, name) for name in clauses)
        groups = defaultdict(list)
        replacements = {}
        for token, m in self.measures.items():
            groups[m.plan.maintable, m.plan.maintable_as, m.child_key, m.parent_key].append(
                (token, m)
            )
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
            or any("\x00" in join for join in plan.joins)
        ):
            for items in groups.values():
                if sum(uses.count(token) for token, _ in items) < 2:
                    continue
                strategy = self.aggregate_strategy
                key_filter = ""
                if strategy in ("auto", "key_filtered"):
                    key_filter = self.correlated_key_filter(plan.where, items[0][1], self.measures)
                if strategy == "auto":
                    strategy = self._choose_aggregate_strategy(plan, items[0][1], key_filter)
                self._join_measures(
                    plan,
                    items,
                    strategy,
                    replacements,
                    key_filter if strategy == "key_filtered" else "",
                )
        for token, measure in self.measures.items():
            if token not in replacements:
                replacements[token] = f" ( {measure.plan.get_sqltext(self.adapter)} ) "
        for attr in clauses:
            setattr(plan, attr, self._replace_measures(getattr(plan, attr), replacements))
        plan.joins = [self._replace_measures(join, replacements) for join in plan.joins]

    def _choose_aggregate_strategy(self, plan, measure, key_filter):
        if plan.limit is not None and not any(token in plan.order_by for token in self.measures):
            # A page sorted by the ranged correlation key can use ordered
            # grouping and stop early. Keep other parent orders conservative.
            if not key_filter or plan.order_by not in (
                measure.parent_key,
                measure.parent_key + " ASC",
            ):
                return "lateral"
        if key_filter:
            pkey = self.table.pkey
            if (
                pkey in self.table.columns
                and measure.parent_key == self.field(self.table, self.basealias, pkey)
                and any(
                    term.startswith(measure.child_key + "=") for term in key_filter.split(" AND ")
                )
            ):
                return "lateral"
            return "key_filtered"
        return "lateral" if plan.where or plan.limit is not None else "grouped"

    @staticmethod
    def _replace_measures(clause, replacements):
        return re.sub("\x00measure[0-9]+\x00", lambda m: replacements.get(m[0], m[0]), clause)

    def _join_measures(self, plan, items, strategy, replacements, key_filter):
        quote = self.adapter.adaptSqlName
        source = items[0][1]
        alias = quote(f"_asq_measure{next(self.measure_ids)}")
        columns = {}
        for token, m in items:
            output = columns.setdefault(m.expression, quote(f"m{len(columns)}"))
            value = f"{alias}.{output}"
            if strategy != "lateral" and m.empty_zero:
                if m.expression.lower().startswith("count("):
                    value = f"COALESCE({value}, 0::bigint)"
                else:
                    value = f"COALESCE({value}, 0)"
            replacements[token] = f"({value})"
        projected = ", ".join(f"{expr} AS {name}" for expr, name in columns.items())
        table = f"{source.plan.maintable} AS {quote(source.plan.maintable_as)}"
        if strategy == "lateral":
            sql = f"LEFT JOIN LATERAL (SELECT {projected} FROM {table} WHERE {source.plan.where}) AS {alias} ON true"
        else:
            predicate = f" WHERE {key_filter}" if key_filter else ""
            sql = (
                f"LEFT JOIN (SELECT {source.child_key} AS k, {projected} FROM {table}{predicate} "
                f"GROUP BY {source.child_key}) AS {alias} ON {alias}.k={source.parent_key}"
            )
        plan.joins.append(sql)


class PostgresQueryCompiler(QueryCompiler):
    context_class = _PostgresContext
    composable = True

    def compose_select(self, query, options, *, count=False):
        from .read_composition import compile_composition

        with self._as_current():
            return compile_composition(self, query, options, count=count)
