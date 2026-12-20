"""Logical dependencies of a SELECT, captured before dialect-specific rewrites.

Each scope owns its references. Do not equate fields from different scopes
because their SQL aliases happen to match. These are positive observations,
not a proof of independence for arbitrary SQL.
"""
from __future__ import annotations

from dataclasses import dataclass

from ._legacy_sql import COLFINDER, RELFINDER
from ._sql_parameters import parameter_matches


@dataclass(frozen=True, slots=True)
class FieldUse:
    table: str
    alias: str
    name: str


@dataclass(frozen=True, slots=True)
class ManyUse:
    path: str
    operation: str
    inputs: tuple[str, ...]
    limit_per_owner: int | None
    dimension: str | None = None


@dataclass(frozen=True, slots=True)
class Reference:
    path: str
    fields: tuple[FieldUse, ...]
    many: tuple[ManyUse, ...]
    children: tuple[SelectDependencies, ...]
    parameters: tuple[str, ...]
    opaque: bool


@dataclass(frozen=True, slots=True)
class Clause:
    name: str
    references: tuple[Reference, ...]
    parameters: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SelectDependencies:
    source: str
    clauses: tuple[Clause, ...] = ()
    limit: int | None = None
    offset: int | None = None
    distinct: bool = False
    locked: bool = False
    inputs: tuple[SelectDependencies, ...] = ()
    outer_paths: tuple[str, ...] = ()
    kind: str = 'select'

    def clause(self, name):
        return next(c for c in self.clauses if c.name == name)

    def uses(self, path):
        """Clauses referencing a field, formula or many relation, in this scope."""
        return tuple(c.name for c in self.clauses if any(
            r.path == path or any(m.path == path for m in r.many) for r in c.references
        ))


def _parameters(sql, dialect):
    if not sql or ':' not in sql:
        return ()
    return tuple(dict.fromkeys(m['parameter'] for m in parameter_matches(sql, dialect)))


class ReferenceBuilder:
    """Short-lived accumulator for one resolved reference, including its formulas."""

    def __init__(self):
        self.fields = {}
        self.many = []
        self.children = []
        self.parameters = {}
        self.opaque = False

    def parameters_in(self, sql, dialect):
        self.parameters.update(dict.fromkeys(_parameters(sql, dialect)))

    def collection(self, path, expr, relation, predicate, bucket, order_by, aggregate, dialect):
        attrs = relation.attributes if getattr(relation, 'tag', None) == 'virtualRelation' else {}
        selectors = []
        if not isinstance(expr, str):
            for _, step in expr.steps:
                selectors.append(step.condition)
                selectors.extend(field for field, _ in step.order)
            operation = 'choice'
            expr = expr.field
        elif predicate is not None:
            operation = 'exists'
        else:
            operation = aggregate or expr.partition('(')[0].lower()
        inputs = {}
        for sql in (expr, predicate, order_by,
                    bucket.field if bucket else None, attrs.get('order_by'), *selectors):
            if not isinstance(sql, str):
                continue
            self.parameters_in(sql, dialect)
            for pattern in (COLFINDER, RELFINDER):
                for match in pattern.finditer(sql):
                    inputs[match[2]] = None
        self.many.append(ManyUse(path, operation, tuple(inputs), attrs.get('limit'),
                                 bucket.field if bucket else None))

    def include(self, source):
        # A collection can serve references in more than one clause.
        self.fields.update(source.fields)
        self.parameters.update(source.parameters)
        self.many.extend(source.many)
        self.children.extend(source.children)
        self.opaque |= source.opaque

    def freeze(self, path):
        return Reference(path, tuple(self.fields), tuple(self.many), tuple(self.children),
                         tuple(self.parameters), self.opaque)


def collect(ctx, columns, where, group_by, having, order_by, limit, offset, distinct, for_update):
    """Use the compiler's existing reference resolution once, in its original order."""
    resolved = {}

    def resolve(path):
        current = ReferenceBuilder()
        ctx.current_reference = current
        try:
            sql = ctx.get_field_alias(path)
        finally:
            ctx.current_reference = None
        many = ctx._many_columns.get(path)
        resolved[path] = current.freeze(many['path'] if many else path)
        return sql

    ctx.references.resolve(resolve)
    clauses = []
    for name, text in (('select', columns), ('where', where), ('group_by', group_by),
                       ('having', having), ('order_by', order_by)):
        keys = dict.fromkeys(m[2] for m in COLFINDER.finditer(text or ''))
        paths = (ctx.references.paths[key] for key in keys if key in ctx.references.paths)
        clauses.append(Clause(name, tuple(resolved[path] for path in paths if path in resolved),
                              _parameters(text, ctx.adapter.dialect)))
    return SelectDependencies(ctx.table.fullname, tuple(clauses), limit, offset, bool(distinct), bool(for_update))
