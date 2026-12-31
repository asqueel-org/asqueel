"""Column rules and non-DDL declarations in the model grammar."""
from __future__ import annotations

from genro_builders.builder import element


def validate_recursive_relation(attrs):
    for key in ('relation', 'through'):
        path = attrs.get(key)
        if key == 'through' and path is None:
            continue
        if not isinstance(path, str) or not path.strip().startswith('@'):
            raise ValueError(f'recursiveRelation: {key} requires a relation path')


class SemanticElements:
    @element(parent_tags='table', sub_tags='')
    def recursiveRelation(self, name: str, relation: str, through: str | None = None):
        """Follow relation at each level, optionally returning to the owner via through."""
        ...

    @element(parent_tags='virtual_columns', sub_tags='relation')
    def bagItemColumn(self, name: str, bagcolumn: str, itempath: str,
                      dtype: str | None = None, group: str | None = None,
                      name_long: str | None = None, name_short: str | None = None,
                      comment: str | None = None):
        ...

    @element(parent_tags='table', sub_tags='', _meta={'attribute_families': ['var_']})
    def virtualRelation(self, name: str, relation: str | None = None, table: str | None = None,
                        condition: str | None = None, ask: dict | None = None,
                        name_long: str | None = None, name_short: str | None = None,
                        comment: str | None = None, order_by: str | None = None,
                        limit: int | None = None, one_one: bool | None = None,
                        query: dict | None = None, **bindings):
        """Declare a filtered collection or an optional related row.

        Conditions apply before ordering. Use limit=1 to choose a row, or
        one_one=True for a pairing expected to be unique. Reads use the
        target primary key to break ties and preserve parents without a match.

        Args:
            name: semantic; Relation name without the initial @.
            relation: semantic; Base inverse path or filtered virtual collection.
            table: semantic; Alternative target by full name. Requires a condition.
            query: semantic; Projected source with columns, optional where, group_by and having.
                Supply table inside query or inherit it from relation.
            condition: semantic; Predicate on target fields. Use :var_name for an owner expression.
            ask: semantic; Prompt metadata, currently unsupported in compiled reads.
            name_long: semantic; Long display label.
            name_short: semantic; Short display label.
            comment: semantic; Description of the relation.
            order_by: semantic; Target expressions with optional ASC or DESC per term.
            limit: semantic; Positive per-owner bound. 1 exposes an optional row, larger values a collection.
            one_one: semantic; Declare uniqueness without creating a database constraint.
            bindings: semantic; var_* expressions on the owner row.
        """
        ...
