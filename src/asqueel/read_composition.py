"""Compile a tree of SELECT scopes. Bind values only after rendering the complete tree."""

from dataclasses import dataclass, replace
from functools import lru_cache
import re
from types import SimpleNamespace

from ._dependencies import SelectDependencies
from ._legacy_sql import embed_field_parameters, split_sql
from ._sql_parameters import substitute_parameters
from .compiler import _TreeContext, model_result_column
from .projected_relations import ColumnOrigin, common_relation, forward_edge
from .contracts import ResultColumn, UnsupportedFeatureError


@dataclass
class _Rows:
    sql: str
    fields: tuple
    bags: tuple
    origins: tuple = ()
    reference: str | None = None
    dependencies: SelectDependencies | None = None


def _fields(plan, ctx):
    """Preserve positions even when one SQL expression has incomplete public metadata."""
    if plan.result_columns:
        fields = plan.result_columns
    else:
        fields = []
        for existing, item in zip(ctx.projected_fields, split_sql(plan.columns), strict=True):
            if existing is not None:
                fields.append(existing)
                continue
            parts = split_sql(item, " AS ")
            if len(parts) != 2:
                raise ValueError("Each exposed column in a composed query needs a name")
            alias = parts[1].strip()
            if alias.startswith('"') and alias.endswith('"'):
                alias = alias[1:-1].replace('""', '"')
            elif re.fullmatch(r"[a-zA-Z_]\w*", alias):
                alias = ctx.compiler.output_name(alias)
            else:
                raise ValueError(f"Unrecognized projected column name: {alias}")
            fields.append(ResultColumn(alias))
    names = [field.name for field in fields]
    limit = ctx.compiler.max_name_length
    if len(split_sql(ctx.expanded_columns)) != len(names) or len(names) != len(set(names)):
        raise ValueError("Composed query requires unique column names")
    if limit is not None and any(len(name.encode()) > limit for name in names):
        raise ValueError(f"Composed query requires column names of at most {limit} bytes")
    return tuple(fields)


def join_projected(ctx, base, fields, slot, relation, *, scope=None):
    """Navigate the proven foreign key of a derived table or a selected query row."""
    quote = ctx.adapter.adaptSqlName
    target = ctx.model.table(relation.target)
    key = ("projected", base, slot, scope)
    if key not in ctx.aliases:
        alias = ctx._allocate_alias(key)
        on = relation.sql(fields, base, alias, quote)
        ctx._join_sink.append(f"LEFT JOIN {ctx.sql_fullname(target)} AS {quote(alias)} ON ({on})")
    return target, ctx.aliases[key]


class _DerivedContext(_TreeContext):
    model_source = False

    def set_projection(self, rows, child_context_type):
        self._child_type = child_context_type
        self.inner_rows = rows
        self.exposed = {field.name: field for field in rows.fields}
        self.references.reserved = (self.exposed, self._many_columns)
        self.slots = {field.name: i for i, field in enumerate(rows.fields)}
        self.relation_plans = {}
        self.cpl.maintable = "\x00from\x00"
        # The first scope component identifies a SELECT, so it can differ
        # across set operands. Any further component is a join, even for
        # a self-join, and cannot supply a field of the root for #THIS.
        self.root_fields: dict[str, str] = {}
        for slot, field in enumerate(rows.fields):
            origins = (branch[slot] for branch in rows.origins)
            sources = {o.source if o is not None and len(o.scope) == 1 else None for o in origins}
            source = sources.pop() if len(sources) == 1 else None
            if source is None:
                continue
            table, _, name = source.rpartition(".")
            if table == self.table.fullname:
                self.root_fields.setdefault(name, field.name)

    def select_plan(self, columns="*", where=None, order_by=None, limit=None, offset=None, **options):
        # A standalone ORDER BY reference can name an output alias. An
        # exposed input of the same name still wins for the $field grammar.
        if order_by:
            projection = columns if isinstance(columns, str) else ",".join(columns)
            aliases = set()
            for item in split_sql(projection.replace(" as ", " AS ")):
                parts = split_sql(item, " AS ")
                if len(parts) == 2:
                    aliases.add(parts[1].strip())
            original = split_sql(order_by)
            terms = []
            for term in original:
                match = re.fullmatch(r"\$(\w+)((?:\s+(?:ASC|DESC))?(?:\s+NULLS (?:FIRST|LAST))?)",
                                     term.strip(), re.I)
                if match and match[1] in aliases and match[1] not in self.exposed:
                    term = self.adapter.adaptSqlName(match[1]) + match[2]
                terms.append(term)
            if terms != list(original):
                order_by = ", ".join(terms)
        plan = super().select_plan(columns, where=where, order_by=order_by, limit=limit, offset=offset, **options)
        quote = self.adapter.adaptSqlName
        flags = {f"{quote(self.basealias)}.{quote(field.name)}"
                 for field in self.exposed.values() if field.dtype == "B"}
        if flags:
            self.adapter.boolean_inputs(plan, flags)
        return plan

    def _root_name(self, name):
        if name not in self.root_fields:
            raise ValueError(f"Project {self.table.fullname}.{name} to navigate this relation")
        return self.adapter.adaptSqlName(self.root_fields[name])

    def field(self, table, alias, name):
        if table is self.table and alias == self.basealias:
            return f"{self.adapter.adaptSqlName(alias)}.{self._root_name(name)}"
        return super().field(table, alias, name)

    def _join_source_column(self, table, name, alias):
        if table is self.table and alias == self.basealias:
            return self._root_name(name)
        return super()._join_source_column(table, name, alias)

    def child_context_type(self):
        return self._child_type

    def embed_where_parameters(self, where):
        symbolic = set()
        for value in self.bindings.embed_values.values():
            if isinstance(value, bytes):
                value = value.decode()
            if not isinstance(value, str) or not value.startswith("@"):
                continue
            head = value.split(".", 1)[0]
            slot = self.slots.get(head[1:])
            if slot is not None and any(
                common_relation(self.model, (row,), slot) for row in self.inner_rows.origins
            ):
                symbolic.add(head)
        projected = SimpleNamespace(columns=self.exposed, virtual_columns={}, relations=symbolic)
        return embed_field_parameters(where, self.bindings.embed_values, projected)

    def select_policies(self, columns, where, **kwargs):
        return columns, where

    def star_columns(self, *, bagFields):
        quote = self.adapter.adaptSqlName
        return [
            "$" + name
            if re.fullmatch(r"\w+", name)
            else f"{quote(self.basealias)}.{quote(name)} AS {quote(name)}"
            for name in self.exposed
        ]

    def _relation(self, field):
        if field not in self.slots:
            raise ValueError(f"Column {field} is not exposed by the inner query")
        if field not in self.relation_plans:
            self.relation_plans[field] = common_relation(
                self.model, self.inner_rows.origins, self.slots[field]
            )
        relation = self.relation_plans[field]
        if relation is None:
            raise ValueError(
                f"No unambiguous projected relation for @{field}: each branch must "
                "expose the same target key, join predicate and its source columns"
            )
        return relation

    def get_field_alias(self, path, curr=None, basealias=None):
        if curr is not None or path in self._many_columns:
            return super().get_field_alias(path, curr, basealias)
        name = path.removeprefix("$")
        quote = self.adapter.adaptSqlName
        if not name.startswith("@"):
            if name not in self.exposed:
                raise ValueError(f"Column {name} is not exposed by the inner query")
            return f"{quote(self.basealias)}.{quote(name)}"
        head, _, tail = name.partition(".")
        target, alias = self._projected_join(head)
        return super().get_field_alias(tail, target.relations, alias)

    def _projected_join(self, head):
        name = head[1:]
        return join_projected(self, self.basealias, self.inner_rows.fields,
                              self.slots[name], self._relation(name))

    def result_column(self, field, name):
        if field in self._many_columns:
            return super().result_column(field, name)
        path = self.references.paths[field]
        if path in self.exposed:
            return replace(self.exposed[path], name=name)
        head, _, tail = path.partition(".")
        column = self.model.table(self._relation(head[1:]).target).column(tail)
        return model_result_column(column, name)

    def _many_path(self, origin, path):
        head, dot, tail = path.partition(".")
        if dot and origin is self.table.relations:
            # Follow an exposed foreign key, including a renamed one. The
            # target row, rather than the projection, owns the inverse edge.
            target = self.model.table(self._relation(head[1:]).target)
            return target.relations, tail.split(".")
        return super()._many_path(origin, path)

    def _compile_many_column(self, alias, bindings, *, curr, path, **options):
        if alias == self.basealias:
            head, dot, tail = path.partition(".")
            if dot:
                target, alias = self._projected_join(head)
                curr, path = target.relations, tail
            elif not self.table.pkeys or not all(k in self.root_fields for k in self.table.pkeys):
                raise UnsupportedFeatureError(
                    "Expose the original primary key in every branch or use the relation in the base query"
                )
        return super()._compile_many_column(alias, bindings, curr=curr, path=path, **options)


@lru_cache(maxsize=None)
def _derived_type(context):
    """Use the adapter's own expression and planning hooks on the outer SELECT."""
    if context is _TreeContext:
        return _DerivedContext
    return type("Derived" + context.__name__, (_DerivedContext, context), {})


def _origin(table, path, scope):
    """Trace a direct model field, keeping distinct instances reached by different joins."""
    while path:
        head, dot, rest = path.removeprefix("$").partition(".")
        if dot:
            node = table.relations.get_node(head)
            if node is None:
                return None
            joiner = node.attr["joiner"]
            target = joiner["one_relation"] if joiner["mode"] == "O" else joiner["many_relation"]
            table, path, scope = table._model.table(target), rest, (*scope, head)
        elif head in table.columns or head in table.composites:
            return ColumnOrigin(f"{table.fullname}.{head}", scope)
        else:
            column = table.virtual_columns.get(head)
            if column is None or column.tag != "aliasColumn":
                return None
            if forward_edge(table._model, column.fullname) is not None:
                # A model alias may explicitly select a different relationship
                # for the same scalar value. Honor its declared forward edge.
                return ColumnOrigin(column.fullname, scope)
            path = column.attributes["relation_path"]
    return None


def _origins(ctx, fields, inner, scope):
    paths = [ctx.projection_paths.get(field.name) for field in fields]
    new_origins = []
    for path in paths:
        expression = ctx._many_columns.get(path, {}).get("expression")
        origin = getattr(expression, "origin", None)
        if origin is not None:
            new_origins.append(replace(origin, scope=(scope, *origin.scope)))
        elif inner is None:
            new_origins.append(_origin(ctx.table, path, (scope,)))
        elif path and path.startswith("@"):
            head, _, tail = path.partition(".")
            table = ctx.model.table(ctx._relation(head[1:]).target)
            new_origins.append(_origin(table, tail, (scope, head)))
        else:
            new_origins.append(None)
    if inner is None:
        return (tuple(new_origins),)
    return tuple(
        dict.fromkeys(
            tuple(
                branch[ctx.slots[path]] if path in ctx.slots else origin
                for path, origin in zip(paths, new_origins)
            )
            for branch in inner.origins
        )
    )


def _type_family(dtype):
    if dtype in ("I", "L", "F", "N", "R", "serial", "serial4"):
        return "numeric"
    if dtype in ("A", "T", "C"):
        return "text"
    if dtype in ("D", "DH", "DHZ", "DT"):
        return "datetime"
    if dtype in ("H", "HZ"):
        return "time"
    return {"B": "boolean", "jsonb": "jsonb"}.get(dtype)


def _set_fields(left, right):
    if len(left) != len(right):
        raise ValueError("Set operation branches must expose the same number of columns")
    result = []
    for a, b in zip(left, right):
        left_type, right_type = _type_family(a.dtype), _type_family(b.dtype)
        if left_type and right_type and left_type != right_type:
            raise ValueError(f"Incompatible types for set column {a.name}: {a.dtype} and {b.dtype}")
        if a.encrypted != b.encrypted:
            raise ValueError(f"Incompatible encryption modes for set column {a.name}")
        if a.source and a.source == b.source and a.dtype == b.dtype:
            result.append(a)
        else:
            result.append(ResultColumn(a.name, a.dtype if a.dtype == b.dtype else None, encrypted=a.encrypted))
    return tuple(result)


def _fuse(text, vector, quote):
    """Reciprocal rank fusion over two limited, independently bound PostgreSQL reads."""
    fields = _set_fields(text.fields[:-1], vector.fields[:-1])
    metrics = (ResultColumn('rank', 'R'), ResultColumn('distance', 'R'),
               ResultColumn('text_position', 'L'), ResultColumn('vector_position', 'L'),
               ResultColumn('score', 'R'))
    if {f.name for f in fields} & {m.name for m in metrics}:
        raise ValueError('Reserved hybrid search result name')
    if text.bags or vector.bags:
        raise UnsupportedFeatureError('Apply Bag conversions after hybrid search')
    # One row per source key even if a relation in the filter multiplied rows.
    def ranked(rows, metric, position):
        return f"""SELECT hits.*, row_number() OVER (ORDER BY {metric}, pkey) AS {position}
                   FROM (SELECT DISTINCT ON (pkey) * FROM ({rows.sql}) candidates
                         ORDER BY pkey, {metric}) hits"""

    lexical = ranked(text, 'rank DESC', 'text_position')
    semantic = ranked(vector, 'distance ASC', 'vector_position')
    projection = ', '.join(f'COALESCE(t.{quote(f.name)}, v.{quote(f.name)}) AS {quote(f.name)}'
                           for f in fields)
    sql = f"""SELECT {projection}, t.rank, v.distance, t.text_position, v.vector_position,
                     COALESCE(1.0::float8 / (60 + t.text_position), 0) +
                     COALESCE(1.0::float8 / (60 + v.vector_position), 0) AS score
              FROM ({lexical}) t FULL JOIN ({semantic}) v ON t.pkey = v.pkey"""
    origins = tuple(branch[:-1] + (None,) * len(metrics)
                    for branch in text.origins + vector.origins)
    return _Rows(sql, fields + metrics, (), origins,
                 dependencies=SelectDependencies('RRF', inputs=(text.dependencies, vector.dependencies)))


class _Scopes:
    def __init__(self, compiler):
        self.compiler = compiler
        self.adapter = compiler.adapter
        self.snapshot = compiler._environment_snapshot()
        self.params = {}
        self.environment = set()
        self.inputs = set()
        self.missing = set()
        self.targets = {}
        self.fixed_inputs = set()
        self.serial = 0
        self.ctes = {}

    def _cte(self, query):
        name, materialized = query._cte
        key = name.casefold()
        if key in self.ctes:
            owner, rows, _ = self.ctes[key]
            if owner is not query:
                raise ValueError(f"Duplicate CTE name: {name}")
            return rows
        if any(not t.sqlschema and t.sqlname.casefold() == key
               for t in self.compiler.model.tables.values()):
            raise ValueError(f"CTE name shadows an unqualified model table: {name}")
        hint = ""
        if materialized is not None:
            if self.adapter.dialect not in ("postgres", "sqlite", "duckdb"):
                raise UnsupportedFeatureError("This adapter does not support CTE materialization hints")
            hint = " MATERIALIZED" if materialized else " NOT MATERIALIZED"
        # Compile the definition independently of each consumer's filter/limit.
        # Dependencies register first, and a shared definition binds only once.
        body = self.render(query._source, part=True)
        if key in self.ctes:
            raise ValueError(f"Duplicate CTE name: {name}")
        quoted = self.adapter.adaptSqlName(name)
        rows = replace(body, sql=f"SELECT * FROM {quoted}", reference=quoted)
        self.ctes[key] = (query, rows, f"{quoted} AS{hint} ({body.sql})")
        return rows

    def render(self, query, overrides=None, *, part=False, counted=False, outer_scopes=(), filtered=False):
        """Render one scope. A part is a set operand or the inner query of a query on a query."""
        query.table.db  # validate handles invalidated by a reload
        if hasattr(query, '_cache_source'):
            from .cached_fetch import projected_rows
            return projected_rows(query._cache_source, self.adapter)
        if query._cte is not None:
            return self._cte(query)
        source = query._source
        options = dict(query._options if overrides is None else overrides)
        if part and not options.get("limit") and not options.get("offset"):
            # The order of a part does not reach the result: render it without
            # ORDER BY, also without the table order. Limit and offset keep it.
            options["order_by"] = ""
        if options.get("for_update"):
            raise UnsupportedFeatureError("FOR UPDATE is not supported in composed reads")
        if isinstance(source, tuple):
            op, first, second = source
            # A limit on a set result is not a limit on its operands.
            # A selective ancestor can still make a global preaggregation
            # expensive. Pass only that hint across a set, never the filter SQL.
            left = self.render(first, part=True, filtered=filtered)
            right = self.render(second, part=True, filtered=filtered)
            if op == 'RRF':
                return _fuse(left, right, self.adapter.adaptSqlName)
            fields = _set_fields(left.fields, right.fields)
            if left.bags != right.bags:
                raise UnsupportedFeatureError(
                    "Set operation branches must use identical Bag conversions"
                )
            set_operand = self.compiler.set_operand
            return _Rows(
                f"{set_operand(left.sql)} {op} {set_operand(right.sql)}",
                fields,
                left.bags,
                tuple(dict.fromkeys(left.origins + right.origins)),
                dependencies=SelectDependencies(op, inputs=(left.dependencies, right.dependencies)),
            )

        table = query.table.model
        if source is None:
            ctx = self.compiler.context_class(
                self.compiler.model,
                table,
                query._params,
                self.adapter,
                self.snapshot,
                db=self.compiler._db,
                compiler=self.compiler,
            )
            ctx.outer_scopes = outer_scopes
            ctx.outer_filter = filtered
            inner = None
        else:
            if options.get("addPkeyColumn") or any(
                key in options
                for key in ("exclude_draft", "exclude_logical_deleted", "ignore_partition")
            ):
                raise UnsupportedFeatureError(
                    "Set row policies and pkey options on the base-table query"
                )
            inner = self.render(
                source, part=True, outer_scopes=(*outer_scopes, options),
                filtered=filtered or bool(options.get("where")),
            )
            ctx = _derived_type(self.compiler.context_class)(
                self.compiler.model,
                table,
                query._params,
                self.adapter,
                self.snapshot,
                db=self.compiler._db,
                compiler=self.compiler,
            )
            ctx.set_projection(inner, self.compiler.context_class)
        ctx.as_source = part
        ctx.projection_paths = {}
        plan = ctx.select_plan(**options)
        self.serial += 1
        prefix = f"read{self.serial}_"
        dynamic = {"env_" + k for k in plan.environment_keys if "env_" + k not in query._params}
        self.environment.update(k for k in plan.environment_keys if "env_" + k in dynamic)
        self.inputs.update(plan.input_parameters)
        query._warn_unused(plan.input_parameters)

        scoped = {}

        def scope(match):
            name = match["parameter"]
            bound = name if name in dynamic else prefix + name
            scoped[name] = bound
            self.params[bound] = plan.params.get(name)
            return ":" + bound

        sql = substitute_parameters(plan.get_sqltext(self.adapter), scope, self.adapter.dialect)
        if counted and plan.order_by and not (plan.limit or plan.offset):
            # COUNT wraps the final SELECT. Keep its joins and bindings even
            # when a parameter appears only in the ordering expression.
            sql += self.adapter.ordered_subquery_suffix
        # Register each placeholder once, before inserting the already scoped
        # inner SQL. Keep separate defaults even when the public names match.
        public = self.compiler._public_parameters(plan, scoped)
        self.missing.update(public - plan.params.keys())
        self.inputs.update(public)
        # Never update only some branches of a single public input.
        self.fixed_inputs.update(set(plan.input_parameters) - public)
        for name in public:
            self.targets.setdefault(name, []).append(scoped[name])
        fields = _fields(plan, ctx)
        bags = tuple(plan.evaluateBagColumns)
        if inner:
            sql = sql.replace("\x00from\x00", inner.reference or f"({inner.sql})")
            if inner.bags:
                raise UnsupportedFeatureError(
                    "Apply Bag conversions in the outermost derived projection"
                )
        dependencies = plan.dependencies
        if inner:
            dependencies = replace(dependencies, inputs=(inner.dependencies,))
        return _Rows(sql, fields, bags, _origins(ctx, fields, inner, self.serial), dependencies=dependencies)


def compile_composition(compiler, query, options, *, count):
    """The compiler supplies the SQL that differs: set operands, output names and contexts."""
    with compiler._as_current():
        scopes = _Scopes(compiler)
        rows = scopes.render(query, options, counted=count)
    if count:
        rows = _Rows(
            f"SELECT COUNT(*) AS gnr_row_count FROM ({rows.sql}) AS counted",
            (ResultColumn("gnr_row_count", "L"),),
            (),
            dependencies=SelectDependencies("count", inputs=(rows.dependencies,)),
        )
    sql = rows.sql
    if scopes.ctes:
        sql = "WITH " + ",\n".join(cte[2] for cte in scopes.ctes.values()) + "\n" + sql
    compiled = compiler.adapter.prepare_sql(sql, scopes.params, scopes.snapshot)
    targets = {}
    collections = []
    for name, names in scopes.targets.items():
        if name in scopes.fixed_inputs:
            continue
        if all(n in compiled.collection_parameters for n in names):
            collections.append(name)
        elif any(n in compiled.collection_parameters
                 or isinstance(scopes.params.get(n), (list, tuple, set, frozenset))
                 or compiler.adapter.parameter_name(n) not in compiled.params for n in names):
            continue
        targets[name] = tuple(names)
    return replace(
        compiled,
        parameter_targets=targets,
        collection_parameters=tuple(sorted(collections)),
        value_parameters=tuple(sorted(targets)),
        columns=tuple(replace(f, origin=rows.origins[0][i])
                      if rows.origins and all(b[i] == rows.origins[0][i] for b in rows.origins)
                      else replace(f, origin=None) for i, f in enumerate(rows.fields)),
        dependencies=rows.dependencies,
        evaluateBagColumns=rows.bags,
        environment_keys=tuple(sorted(scopes.environment)),
        input_parameters=tuple(sorted(scopes.inputs)),
        missing_parameters=tuple(sorted(scopes.missing)),
    )
