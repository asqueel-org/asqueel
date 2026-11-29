"""Compile a tree of SELECT scopes. Bind values only after rendering the complete tree."""

from dataclasses import dataclass, replace
import re
from types import SimpleNamespace

from ._legacy_sql import embed_field_parameters, split_sql
from ._sql_parameters import substitute_parameters
from .compiler import _TreeContext
from .contracts import ResultColumn, UnsupportedFeatureError


@dataclass
class _Rows:
    sql: str
    fields: tuple
    bags: tuple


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
                alias = alias.lower()
            else:
                raise ValueError(f"Unrecognized projected column name: {alias}")
            fields.append(ResultColumn(alias))
    names = [field.name for field in fields]
    if (
        len(split_sql(ctx.expanded_columns)) != len(names)
        or len(names) != len(set(names))
        or any(len(name.encode()) > 63 for name in names)
    ):
        raise ValueError(
            "Composed query requires unique PostgreSQL column names of at most 63 bytes"
        )
    return tuple(fields)


class _DerivedContext(_TreeContext):
    model_source = False

    def set_projection(self, fields, child_context_type):
        self._child_type = child_context_type
        self.exposed = {field.name: field for field in fields}

    def child_context_type(self):
        return self._child_type

    def embed_where_parameters(self, where):
        relations = {
            "@" + name
            for name, col in self.exposed.items()
            if col.source == f"{self.table.fullname}.{name}" and "@" + name in self.table.relations
        }
        projected = SimpleNamespace(columns=self.exposed, virtual_columns={}, relations=relations)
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

    def get_field_alias(self, path, curr=None, basealias=None, parent=None):
        if curr is None:
            name = path.removeprefix("$")
            if name.startswith("@"):
                self._relation_origin(name.split(".")[0][1:])
            else:
                if name not in self.exposed:
                    raise ValueError(f"Column {name} is not exposed by the inner query")
                quote = self.adapter.adaptSqlName
                return f"{quote(self.basealias)}.{quote(name)}"
        return super().get_field_alias(path, curr, basealias, parent)

    def _relation_origin(self, name):
        field = self.exposed.get(name)
        if (
            field is None
            or field.source != f"{self.table.fullname}.{name}"
            or name not in self.table.columns
        ):
            raise ValueError(f"No exposed direct relational column for @{name}")

    def _join_source_column(self, table, name, alias):
        if alias == self.basealias and table is self.table:
            self._relation_origin(name)
            return self.adapter.adaptSqlName(name)
        return super()._join_source_column(table, name, alias)

    def result_column(self, field, name):
        path = self.references.paths[field]
        if path in self.exposed:
            return replace(self.exposed[path], name=name)
        return super().result_column(field, name)

    def expand_many_operations(self, expression, *, curr=None, projection=False):
        if expression and re.search(r"@\w+\.(?:aggr|order_by)\s*\(", expression):
            raise UnsupportedFeatureError(
                "A derived query exposes columns; aggregate the relation in its base query"
            )
        return super().expand_many_operations(expression, curr=curr, projection=projection)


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
        if a.source and a.source == b.source and a.dtype == b.dtype:
            result.append(a)
        else:
            result.append(ResultColumn(a.name, a.dtype if a.dtype == b.dtype else None))
    return tuple(result)


class _Scopes:
    def __init__(self, compiler):
        self.compiler = compiler
        self.adapter = compiler.adapter
        self.snapshot = compiler._environment_snapshot()
        self.params = {}
        self.environment = set()
        self.inputs = set()
        self.serial = 0

    def render(self, query, overrides=None):
        query.table.db  # validate handles invalidated by a reload
        source = query._source
        options = dict(query._options if overrides is None else overrides)
        if options.get("for_update"):
            raise UnsupportedFeatureError("FOR UPDATE is not supported in composed reads")
        if isinstance(source, tuple):
            op, first, second = source
            left, right = self.render(first), self.render(second)
            fields = _set_fields(left.fields, right.fields)
            if left.bags != right.bags:
                raise UnsupportedFeatureError(
                    "Set operation branches must use identical Bag conversions"
                )
            return _Rows(f"({left.sql}) {op} ({right.sql})", fields, left.bags)

        table = query.table.model
        if source is None:
            ctx = self.compiler.context_class(
                self.compiler.model,
                table,
                query._params,
                self.adapter,
                self.snapshot,
                db=self.compiler._db,
            )
            inner = None
        else:
            if options.get("addPkeyColumn") or any(
                key in options
                for key in ("exclude_draft", "exclude_logical_deleted", "ignore_partition")
            ):
                raise UnsupportedFeatureError(
                    "Set row policies and pkey options on the base-table query"
                )
            inner = self.render(source)
            ctx = _DerivedContext(
                self.compiler.model,
                table,
                query._params,
                self.adapter,
                self.snapshot,
                db=self.compiler._db,
            )
            ctx.set_projection(inner.fields, self.compiler.context_class)
        plan = ctx.select_plan(**options)
        if inner:
            plan.maintable = "\x00from\x00"
        self.serial += 1
        prefix = f"read{self.serial}_"
        dynamic = {"env_" + k for k in plan.environment_keys if "env_" + k not in query._params}
        self.environment.update(k for k in plan.environment_keys if "env_" + k in dynamic)
        self.inputs.update(plan.input_parameters)
        query._warn_unused(plan.input_parameters)

        def scope(match):
            name = match["parameter"]
            bound = name if name in dynamic else prefix + name
            self.params[bound] = plan.params.get(name)
            return ":" + bound

        sql = substitute_parameters(plan.get_sqltext(self.adapter), scope, self.adapter.dialect)
        fields = _fields(plan, ctx)
        bags = tuple(plan.evaluateBagColumns)
        if inner:
            sql = sql.replace("\x00from\x00", f"({inner.sql})")
            if inner.bags:
                raise UnsupportedFeatureError(
                    "Apply Bag conversions in the outermost derived projection"
                )
        return _Rows(sql, fields, bags)


def compile_composition(compiler, query, options, *, count):
    scopes = _Scopes(compiler)
    rows = scopes.render(query, options)
    if count:
        rows = _Rows(
            f"SELECT COUNT(*) AS gnr_row_count FROM ({rows.sql}) AS counted",
            (ResultColumn("gnr_row_count", "L"),),
            (),
        )
    compiled = compiler.adapter.prepare_sql(rows.sql, scopes.params, scopes.snapshot)
    return replace(
        compiled,
        columns=rows.fields,
        evaluateBagColumns=rows.bags,
        environment_keys=tuple(sorted(scopes.environment)),
        input_parameters=tuple(sorted(scopes.inputs)),
    )
