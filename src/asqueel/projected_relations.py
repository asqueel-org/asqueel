"""Prove a forward join from the columns actually exposed by every set operand."""

from dataclasses import dataclass, replace
import re

from .compiler import between_join_condition


@dataclass(frozen=True)
class ColumnOrigin:
    # scope distinguishes two instances of the same table reached by different joins.
    source: str
    scope: tuple


@dataclass(frozen=True)
class _Local:
    slots: frozenset
    dtype: str
    collation: str | None


@dataclass(frozen=True)
class _Target:
    sqlname: str


@dataclass(frozen=True)
class ProjectedRelation:
    target: str
    insensitive: object
    tokens: tuple

    def common(self, other):
        if (
            other is None
            or self.target != other.target
            or self.insensitive != other.insensitive
            or len(self.tokens) != len(other.tokens)
        ):
            return None
        parts = []
        for left, right in zip(self.tokens, other.tokens):
            if isinstance(left, _Local) and isinstance(right, _Local):
                slots = left.slots & right.slots
                if not slots or (left.dtype, left.collation) != (right.dtype, right.collation):
                    return None
                parts.append(replace(left, slots=slots))
            elif left == right:
                parts.append(left)
            else:
                return None
        return replace(self, tokens=tuple(parts))

    @property
    def local_slots(self):
        return {min(token.slots) for token in self.tokens if isinstance(token, _Local)}

    def sql(self, fields, outer_alias, target_alias, quote):
        parts = []
        for token in self.tokens:
            if isinstance(token, _Local):
                parts.append(f"{quote(outer_alias)}.{quote(fields[min(token.slots)].name)}")
            elif isinstance(token, _Target):
                parts.append(f"{quote(target_alias)}.{quote(token.sqlname)}")
            else:
                parts.append(token)
        return " ".join(parts)


# Explicit join predicates can refer to projected local columns, physical target
# columns and literals. Opaque SQL and branch-local bindings have no proven
# meaning after a set operation. Never evaluate them against the left branch.
_TOKEN = re.compile(
    r"""\s+|'(?:[^']|'')*'|@\w+\.\w+|\$\w+|<=|>=|<>|!=|[=<>(),]|\d+(?:\.\d+)?|\w+"""
)
_WORDS = {
    "AND",
    "OR",
    "NOT",
    "IS",
    "NULL",
    "TRUE",
    "FALSE",
    "BETWEEN",
    "LOWER",
    "UPPER",
    "COALESCE",
}


def forward_edge(model, source):
    registry = model.relations.get_item(source.rsplit(".", 1)[0])
    if registry is None:
        return None
    return next(
        (
            item
            for item in registry
            if item.attr["mode"] == "O" and item.attr["many_relation"] == source
        ),
        None,
    )


def _relation_at(model, origins, slot):
    anchor = origins[slot]
    if anchor is None:
        return None
    table = model.table(anchor.source)
    name = anchor.source.rsplit(".", 1)[1]
    node = forward_edge(model, anchor.source)
    if node is None:
        return None
    joiner = node.attr
    if any(joiner.get(k) for k in ("external_relation", "storefield", "resolver_kwargs")):
        return None
    target = model.table(joiner["one_relation"])
    store = joiner.get("_storename", target.pkg.attributes.get("storename"))
    if joiner.get("storefield") is not False and store not in (None, "_main_db"):
        return None

    def local(field):
        column = table.column(field) if field == name else table.columns.get(field)
        if column is None:
            return None
        if field == name:
            # Repeated projections of one FK might represent different FKs in
            # another operand. The navigated slot is always its own key.
            slots = frozenset([slot])
        else:
            wanted = ColumnOrigin(column.fullname, anchor.scope)
            slots = frozenset(i for i, origin in enumerate(origins) if origin == wanted)
        if not slots:
            return None
        return _Local(slots, column.dtype, column.attributes.get("collation"))

    def tokens_for(condition):
        parts = []
        pos = 0
        while pos < len(condition):
            match = _TOKEN.match(condition, pos)
            if match is None:
                return None
            word = match[0]
            pos = match.end()
            if word.isspace():
                continue
            if word.startswith("$"):
                part = local(word[1:])
                if part is None:
                    return None
            elif word.startswith("@"):
                label, field = word.split(".")
                if label != node.label or field not in target.columns:
                    return None
                part = _Target(target.columns[field].sqlname)
            elif word.startswith("'") and any(sigil in word for sigil in ("@", "$", "#")):
                # The legacy field/template resolver also inspects quoted text.
                return None
            elif word[0].isalpha() or word[0] == "_":
                part = word.upper()
                if part not in _WORDS:
                    return None
            else:
                part = word
            parts.append(part)
        return tuple(parts)

    # Use the same predicate-selection order as a base table forward join.
    condition = joiner.get("join_on") or joiner.get("cnd")
    if condition:
        parts = tokens_for(condition)
    elif joiner.get("between"):
        parts = tokens_for(between_join_condition(joiner["between"]))
    else:
        remote_name = joiner["one_relation"].rsplit(".", 1)[1]
        pairs = zip(table.physical_columns(name), target.physical_columns(remote_name), strict=True)
        parts = []
        for field, distant in pairs:
            left = local(field)
            if left is None or distant not in target.columns:
                return None
            right = _Target(target.columns[distant].sqlname)
            if parts:
                parts.append("AND")
            if joiner.get("case_insensitive") == "Y":
                parts.extend(("LOWER", "(", left, ")", "=", "LOWER", "(", right, ")"))
            else:
                parts.extend((left, "=", right))
    if not parts:
        return None
    return ProjectedRelation(joiner["one_relation"], joiner.get("case_insensitive"), tuple(parts))


def common_relation(model, origins, slot):
    result = _relation_at(model, origins[0], slot)
    for branch in origins[1:]:
        if result is None:
            break
        result = result.common(_relation_at(model, branch, slot))
    return result
