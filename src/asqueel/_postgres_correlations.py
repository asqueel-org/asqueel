"""Conservative proofs for PostgreSQL correlated reads. Unknown shapes stay scalar."""

from dataclasses import dataclass, field as dataclass_field
import re

from ._legacy_sql import split_sql
from .sql_compiled_query import SqlCompiledQuery


@dataclass(frozen=True)
class Correlation:
    table: str
    alias: str
    foreign: str
    parent: str
    predicates: tuple["Predicate", ...] = ()

    # A T key can map to text or citext, whose grouping equality differs.
    groupable: bool = True

    def restriction(self, grouped):
        terms = [f"{self.foreign} IS NOT NULL"] if grouped else [self.equality]
        terms.extend(p.sql() for p in self.predicates)
        return " AND ".join(terms)

    @property
    def equality(self):
        return f"{self.foreign}={self.parent}"


@dataclass(frozen=True)
class Predicate:
    field: str
    operator: str
    value: str = dataclass_field(compare=False)
    identity: tuple

    def sql(self):
        return f"{self.field} {self.operator} {self.value}"


@dataclass(frozen=True)
class Measure:
    plan: SqlCompiledQuery
    source: Correlation
    function: str
    expression: str
    filters: tuple[Predicate, ...]
    threshold: tuple[str, str] | None = None
    nested: bool = False

    def projection(self):
        if not self.filters:
            return self.expression
        predicate = " AND ".join(f.sql() for f in self.filters)
        return f"{self.expression} FILTER (WHERE {predicate})"


def physical(child, name, types):
    field = child.table.columns.get(name)
    if field is None or name in child.table.virtual_columns or field.dtype not in types:
        return None
    return child.field(child.table, child.basealias, name)


def parameter_filters(child, terms):
    """Prove simple conjuncts against physical fields. Keep SQL names for rendering only."""
    predicates = []
    for term in terms:
        match = re.fullmatch(r"\s*\$(\w+)\s*(>=|<=|<>|=|<|>)\s*:(\w+)\s*", term)
        if not match:
            return None
        name, operator, parameter = match.groups()
        column = physical(child, name, ("I", "L", "N", "D", "A", "C", "T"))
        if not column:
            return None
        bound = child.bindings.names.get(parameter, parameter)
        predicates.append(Predicate(column, operator, ":" + bound, child.bindings.identity(bound)))
    return tuple(predicates)


def same_where(actual, expected):
    # Only called for the restricted grammar above and fixed date literals.
    return re.sub(r"\s+", "", actual) == re.sub(r"\s+", "", f"({expected})")


def scalar_measure(child, columns):
    """Prove a single typed field, arithmetic on physical fields, or a child measure."""
    match = re.fullmatch(r"(SUM|AVG|MIN|MAX|COUNT)\((?:DISTINCT )?(.*)\)", columns)
    if not match:
        return None
    function, value = match.groups()
    if child.nested_measure == function:
        return function.lower()
    # Do not hoist arbitrary expressions, division, parameters or volatile calls.
    if not re.fullmatch(r"\$\w+(?:\s*[-+*]\s*\$\w+)*", value):
        return None
    fields = re.findall(r"\$(\w+)", value)
    types = ("I", "L", "N")
    if len(fields) == 1 and function in ("COUNT", "MIN", "MAX"):
        types += ("D", "A", "C", "T")
    if all(physical(child, field, types) for field in fields):
        return function.lower()
    return None


def measure_for(ctx, plan, child, owner, alias, correlation, columns, many):
    if (
        not correlation
        or plan.joins
        or plan.group_by
        or plan.having
        or plan.distinct
        or plan.order_by
        or plan.limit is not None
        or plan.offset is not None
        or plan.for_update
    ):
        return None
    equality, *terms = [many.equality] if many else correlation.split(" AND ")
    if terms and not ctx.extended_measures:
        return None
    restrictions = parameter_filters(child, terms)
    if restrictions is None:
        return None
    keys = re.fullmatch(r"\s*\$(\w+)\s*=\s*#THIS\.(\w+)\s*", equality)
    if not keys:
        return None
    remote, local = keys.groups()
    parent = ctx.model.table(owner.tbl_name, pkg=owner.pkg_name)
    if local not in parent.columns or local in parent.virtual_columns:
        return None
    dtype = parent.columns[local].dtype
    foreign = physical(child, remote, (dtype,))
    if not foreign or dtype not in ("I", "L", "A", "C", "T"):
        return None
    source = Correlation(
        plan.maintable, plan.maintable_as, foreign, ctx.field(parent, alias, local), restrictions,
        groupable=dtype != "T",
    )
    filters = many.filters if many else ()
    if filters and not ctx.extended_measures:
        return None
    parsed = parse_filters(ctx, source, child, filters, plan.where)
    if parsed is None:
        return None
    predicates, threshold = parsed
    expression = split_sql(plan.columns, " AS ")[0].strip()
    if re.fullmatch(r"count\(\*\)", columns, re.I):
        fn = "count"
    else:
        plain = re.fullmatch(r"(sum|min|max|avg)\(\$(\w+)\)", columns, re.I)
        zero = re.fullmatch(r"coalesce\(sum\(\$(\w+)\),\s*0(?:::numeric)?\)", columns, re.I)
        ratio = re.fullmatch(r"SUM\(\$(\w+)\) / NULLIF\(COUNT\(\*\), 0\)", columns, re.I)
        if many and ctx.extended_measures and not plain:
            scalar = scalar_measure(child, columns)
            if scalar:
                return Measure(plan, source, scalar, expression, predicates, threshold,
                               nested=child.nested_measure is not None)
        if plain:
            fn, name = plain[1].lower(), plain[2]
        elif not filters and (zero or ratio):
            fn, name = ("zero", zero[1]) if zero else ("ratio", ratio[1])
        else:
            return None
        if fn not in ("sum", "zero") and not ctx.extended_measures:
            return None
        types = ("I", "L", "N", "D") if fn in ("min", "max") else ("I", "L", "N")
        if not physical(child, name, types):
            return None
    return Measure(plan, source, fn, expression, predicates, threshold)


def parse_filters(ctx, source, child, filters, where):
    """Prove every predicate, including the absence of implicit row policies."""
    expected = [source.restriction(False)]
    predicates = []
    threshold = None
    for condition in filters:
        parts = []
        for term in condition.split(" AND "):
            date = re.fullmatch(r"(\$\w+) (>=|<) ('[0-9]{4}-[0-9]{2}-[0-9]{2}')", term)
            bound = re.fullmatch(r"(\$\w+) > \(\( (\x00measure\d+\x00) \)\)", term)
            if date:
                field = physical(child, date[1][1:], ("D",))
                if not field:
                    return None
                predicates.append(Predicate(field, date[2], date[3], ("literal", date[3])))
                parts.append(predicates[-1].sql())
            elif bound and not threshold:
                field = physical(child, bound[1][1:], ("I", "L", "N"))
                dep = ctx.measures.get(bound[2])
                if not field or not dep or dep.source != source:
                    return None
                # Preserve AVG's NULL semantics. The threshold SELECT only
                # reproduces a simple, unfiltered aggregate of this source.
                if dep.function != "ratio" and not (
                    dep.function == "avg" and not dep.filters and not dep.threshold
                    and re.fullmatch(r'AVG\("\w+"\."\w+"\)', dep.expression, re.I)
                ):
                    return None
                threshold = (field, dep.expression)
                parts.append(f"{field} > (( {bound[2]} ))")
            else:
                params = parameter_filters(child, [term])
                if not params:
                    return None
                predicates.extend(params)
                parts.append(params[0].sql())
        expected.append(" AND ".join(parts))
    body = " AND ".join(f"({part})" for part in expected) if filters else expected[0]
    if not same_where(where, body):
        return None
    return tuple(predicates), threshold


def full_scan(plan, tokens):
    """A parent predicate or page may select very few keys. A ranking on the
    measures themselves still needs the entire input before applying its limit.
    """
    # Ordinary left joins used to display a related field do not restrict parents.
    if (
        plan.offset is not None
        or plan.distinct
        or any(not join.startswith("LEFT JOIN ") for join in plan.joins)
    ):
        return False
    if not plan.where and plan.limit is None:
        return True
    if not any(t in plan.order_by for t in tokens):
        return False
    for token in tokens:
        if re.fullmatch(rf"[(\s]*{re.escape(token)}[)\s]*>=\s*:\w+\s*\)*", plan.where):
            return True
    return False


@dataclass(frozen=True)
class GroupedTop:
    """One deterministic choice and its exact join path, independent of output aliases."""

    source: Correlation
    joins: tuple[str, ...]
    key: str
    ranking: str

    def render(self, adapter, extras, grouped, prefix):
        src = self.source
        table = f"{src.table} AS {adapter.adaptSqlName(src.alias)}"
        relation = " ".join((table, *self.joins))
        restriction = src.restriction(grouped)
        if restriction:
            relation += " WHERE " + restriction
        fields = [f"{self.key} AS {prefix}_chosen"]
        for expression, name in extras.items():
            # A NULL group wins legitimately, but equality against NULL matches no rows.
            fields.append(f"CASE WHEN {self.key} IS NOT NULL THEN {expression} END AS {name}")
        columns = ", ".join(fields)
        if grouped:
            return (
                f"SELECT DISTINCT ON ({src.foreign}) {src.foreign} AS {prefix}_k, {columns} "
                f"FROM {relation} GROUP BY {src.foreign}, {self.key} "
                f"ORDER BY {src.foreign}, {self.ranking}"
            )
        return (
            f"SELECT {columns} FROM {relation} "
            f"GROUP BY {self.key} ORDER BY {self.ranking} LIMIT 1"
        )


def grouped_top(ctx, plan, child, correlation, columns, group_by, order_by):
    if (
        plan.limit != 1
        or plan.offset is not None
        or plan.having
        or plan.distinct
        or plan.for_update
        or not correlation
        or columns != group_by
        or not order_by
    ):
        return None
    # Admit only physical keys, an explicit tie break and simple relation edges.
    equality, *terms = correlation.split(" AND ")
    restrictions = parameter_filters(child, terms)
    if restrictions is None:
        return None
    keys = re.fullmatch(r"(\$\w+|(?:@\w+\.)+\w+)=#THIS\.(\w+)", equality)
    sort = re.fullmatch(rf"SUM\(\$(\w+)\) DESC, {re.escape(columns)}", order_by, re.I)
    if not keys or not sort or not re.fullmatch(r"\$\w+|(?:@\w+\.)+\w+", columns):
        return None
    parent = physical(ctx, keys[2], ("I", "L", "A", "C", "T"))
    amount = physical(child, sort[1], ("I", "L", "N"))
    if not parent or not amount:
        return None
    field = r'"\w+"\."\w+"'
    equality = re.match(rf"\(({field})={re.escape(parent)}", plan.where)
    if not equality:
        return None
    src = Correlation(
        plan.maintable, plan.maintable_as, equality[1], parent, restrictions,
        groupable=ctx.table.columns[keys[2]].dtype != "T",
    )
    key = plan.group_by
    if not (
        same_where(plan.where, src.restriction(False))
        and re.fullmatch(field, key)
        and plan.columns.startswith(key + " AS ")
        and plan.order_by == f"SUM({amount}) DESC, {key}"
    ):
        return None
    if not all(
        re.fullmatch(
            rf'LEFT JOIN "\w+"(?:\."\w+")? AS "\w+" ON \(\({field}\)={field}\)', join.strip()
        )
        for join in plan.joins
    ):
        return None
    return GroupedTop(src, tuple(plan.joins), key, plan.order_by)


@dataclass(frozen=True)
class WinnerAggregate:
    """An aggregate over the group selected by a particular top-1."""

    function: str
    argument: str
    bounded: bool

    @property
    def expression(self):
        return f"{self.function}({self.argument})"

    def can_project(self, top):
        # The ranking is evaluated on all groups anyway. An additional
        # unbounded numeric SUM/AVG can overflow on a losing group.
        return self.bounded or top.ranking == f"{self.expression} DESC, {top.key}"

    def reference(self, alias, name):
        value = f"{alias}.{name}"
        # The left join supplies NULL on empty input. A winning NULL key
        # also matches no rows under the dependent equality predicate.
        return f"COALESCE({value}, 0)" if self.function == "COUNT" else value


def winner_aggregate(child, columns, projection):
    match = re.fullmatch(r"(SUM|AVG|MIN|MAX|COUNT)\((?:\$(\w+)|\*)\)", columns, re.I)
    if not match:
        return None
    function, name = match[1].upper(), match[2]
    bounded = True
    if name is None:
        if function != "COUNT":
            return None
        argument = "*"
    else:
        types = ("I", "L", "N")
        if function in ("COUNT", "MIN", "MAX"):
            types += ("D", "A", "C", "T")
        argument = physical(child, name, types)
        if not argument:
            return None
        column = child.table.columns[name]
        if column.dtype == "N" and function in ("SUM", "AVG"):
            size = str(column.attributes.get("size") or "")
            bounded = bool(re.fullmatch(r"[1-9]\d*(?:,\d+)?", size))
    if split_sql(projection, " AS ")[0].strip() != f"{match[1]}({argument})":
        return None
    return WinnerAggregate(function, argument, bounded)


def dependent_aggregate(plan, child, columns, choices, correlation):
    """The only extra predicate must compare the grouped key with this exact choice."""
    if (
        plan.limit is not None
        or plan.offset is not None
        or plan.group_by
        or plan.having
        or plan.order_by
        or plan.distinct
        or plan.for_update
    ):
        return None
    if not choices:
        return None
    aggregate = winner_aggregate(child, columns, plan.columns)
    if aggregate is None:
        return None
    # Compare independently mangled restrictions before folding a dependent aggregate.
    terms = correlation.split(" AND ")
    if len(terms) < 2:
        return None
    restrictions = parameter_filters(child, terms[1:-1])
    for top, token in choices.items():
        src = top.source
        if (
            src.table == plan.maintable
            and src.alias == plan.maintable_as
            and top.joins == tuple(plan.joins)
            and restrictions == src.predicates
            and same_where(plan.where, " AND ".join([
                src.equality, *(p.sql() for p in restrictions), f"{top.key}=( {token} )"
            ]))
        ):
            return token, aggregate
    return None
