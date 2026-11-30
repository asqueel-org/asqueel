"""PostgreSQL read plans: the base compiler with the SQL forms that PostgreSQL adds or changes."""

from collections import defaultdict
from itertools import count
import re

from .compiler import QueryCompiler, _TreeContext


class _PostgresContext(_TreeContext):
    # Tests and the benchmark can keep the scalar subqueries without changing the query API.
    share_aggregates = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.measures = {}
        self.measure_ids = (
            self.parent.measure_ids if isinstance(self.parent, _PostgresContext) else count()
        )

    def child_expression(
        self, plan, child, owner, alias, correlation, columns, aggregate, exists, row_alias, cast
    ):
        if self.share_aggregates and aggregate is None and not exists and not cast:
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
        """Compute aggregates on the same correlation once, in one LEFT JOIN LATERAL.

        An aggregate used once keeps its scalar subquery. So do all aggregates of
        a plan with GROUP BY, HAVING, FOR UPDATE or SQL that the proof cannot read.
        """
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
                if sum(uses.count(token) for token, _ in items) >= 2:
                    self._join_measures(plan, items, replacements)
        for token, measure in self.measures.items():
            if token not in replacements:
                replacements[token] = f" ( {measure.plan.get_sqltext(self.adapter)} ) "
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
        source = items[0][1]
        alias = quote(f"_asq_measure{next(self.measure_ids)}")
        columns = {}
        for token, m in items:
            output = columns.setdefault(m.expression, quote(f"m{len(columns)}"))
            replacements[token] = f"({alias}.{output})"
        projected = ", ".join(f"{expr} AS {name}" for expr, name in columns.items())
        table = f"{source.plan.maintable} AS {quote(source.plan.maintable_as)}"
        plan.joins.append(
            f"LEFT JOIN LATERAL (SELECT {projected} FROM {table} WHERE {source.plan.where}) AS {alias} ON true"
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

    context_class = _PostgresContext
    # PostgreSQL truncates longer identifiers.
    max_name_length = 63

    def output_name(self, name):
        # PostgreSQL folds unquoted output names before the outer SELECT sees them.
        return name.lower()

    def set_operand(self, sql):
        return f"({sql})"
