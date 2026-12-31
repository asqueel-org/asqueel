"""Shared, driver-independent contracts of the native PostgreSQL profile.

Names are logical unless explicitly prefixed with ``sql_``. SQL expressions
are authored application code; values belong exclusively in query parameters.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from ._dependencies import SelectDependencies


class UnsupportedFeatureError(ValueError):
    """The requested feature is outside the declared native profile."""


def not_available(subject):
    """The error of a legacy feature absent from this release, naming what the user wrote."""
    return UnsupportedFeatureError(f'{subject} is not available in this release')


def refused_property(subject):
    """A property whose read raises the error of a legacy feature absent from this release."""
    def refuse(self):
        raise not_available(subject)
    return property(refuse)


class UnusedQueryParameterWarning(UserWarning):
    """A query keyword that the compiled query does not use; the query still runs."""


@dataclass(frozen=True)
class RowPolicies:
    draft_field: str | None = None
    logical_deletion_field: str | None = None


@dataclass(frozen=True)
class ResultColumn:
    name: str
    dtype: str | None = None
    source: str | None = None
    ui: Mapping[str, Any] = field(default_factory=dict)
    encrypted: str | None = None
    origin: Any = field(default=None, compare=False, repr=False)

    @property
    def computed(self):
        return None


@dataclass(frozen=True)
class ComputedResultColumn(ResultColumn):
    computed: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: Mapping[str, Any] = field(default_factory=dict)
    columns: tuple[ResultColumn, ...] = ()
    # Existing positional constructors remain PostgreSQL/psycopg statements.
    dialect: str = 'postgres'
    binding: str = 'psycopg_named'
    # Environment keys read into the :env_* parameters at every execution.
    environment_keys: tuple[str, ...] = ()
    # Original caller parameter names consumed before scoped SQL renaming.
    input_parameters: tuple[str, ...] = ()
    for_update: bool | str = False
    lock_table: str | None = None
    lock_column: str | None = None
    # (field, separateCols) of the #BAG/#BAGCOLS columns, turned into Bags after fetch.
    evaluateBagColumns: tuple[tuple[str, bool], ...] = ()

    # Public placeholders that can be rebound at execution.
    value_parameters: tuple[str, ...] = field(default=(), repr=False, compare=False)

    collection_parameters: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # Before driver formatting, only for adapters with variable placeholder counts.
    expansion_template: tuple[str, Mapping[str, Any]] | None = field(default=None, repr=False, compare=False)

    # Drivers may fill absent placeholders with None. Keep their original names
    # so execution can distinguish omission from an explicitly bound SQL NULL.
    missing_parameters: tuple[str, ...] = ()

    # Public name -> logical placeholders allocated in the SELECT scopes.
    # Driver-specific name conversion happens after expanding an override.
    parameter_targets: Mapping[str, tuple[str, ...]] = field(default_factory=dict, repr=False, compare=False)

    # Compile-time provenance only. Driver bindings and query equality are unchanged.
    dependencies: SelectDependencies | None = field(default=None, repr=False, compare=False)

    def require_parameters(self, supplied=()):
        if self.missing_parameters:
            missing = [name for name in self.missing_parameters if name not in supplied]
            if missing:
                raise ValueError('Missing query parameters: ' + ', '.join(missing))

    def __post_init__(self):
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))
        object.__setattr__(self, "parameter_targets", MappingProxyType(dict(self.parameter_targets)))
