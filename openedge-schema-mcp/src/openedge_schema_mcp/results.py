"""Shapes of the tool results, so MCP clients get an output schema.

Keys are declared in the order the results are built: the MCP SDK validates a tool result against
its TypedDict and writes the structured content in declaration order. A key that is only present
in some results is ``NotRequired``. Results whose keys are a Python keyword (``from``) use the
functional ``TypedDict`` syntax. The module does not use ``from __future__ import annotations``,
so pydantic can resolve the type parameter of ``Page``.
"""

from typing import Literal, NotRequired, TypedDict

Cardinality = Literal["many-to-one", "one-to-one", "many-to-many"]
Classification = Literal["additive", "potential_data_migration", "breaking"]

# Schema object details (``schema_details``) leave out unset and default attributes, so their keys vary.
SchemaDetails = dict[str, object]


class Page[T](TypedDict):
    """At most ``limit`` items; ``truncated`` is true when more matched.

    Tools return one of the concrete pages below: the MCP SDK cannot build an output schema from a
    parameterized generic, and would wrap the result in ``{"result": ...}``.
    """

    items: list[T]
    truncated: bool


# --------------------------------------------------------------------------- schema


class DatabaseInfo(TypedDict):
    name: str
    schema_file: str
    aliases: list[str]


class TableSummary(TypedDict):
    name: str
    description: NotRequired[str]


class FieldMatch(TypedDict):
    table: str
    field: str
    data_type: str
    label: NotRequired[str]
    validation_expression: NotRequired[str]


class SearchMatch(TypedDict):
    kind: Literal["table", "field"]
    table: str
    name: str


class TablePage(TypedDict):
    items: list[TableSummary]
    truncated: bool


class FieldMatchPage(TypedDict):
    items: list[FieldMatch]
    truncated: bool


class SearchMatchPage(TypedDict):
    items: list[SearchMatch]
    truncated: bool


class SequenceInfo(TypedDict):
    name: str
    initial: str | None
    increment: str | None
    minimum: str | None
    maximum: str | None
    cycle_on_limit: bool
    multitenant: bool


# --------------------------------------------------------------------------- relationships


class RelationshipEndpointDetails(TypedDict):
    database: str
    table: str
    fields: list[str]


RelationshipDetails = TypedDict(
    "RelationshipDetails",
    {
        "from": RelationshipEndpointDetails,
        "to": RelationshipEndpointDetails,
        "cardinality": Cardinality,
        "source": Literal["configured"],
        "name": NotRequired[str],
        "description": NotRequired[str],
    },
)

SuggestedRelationship = TypedDict(
    "SuggestedRelationship",
    {
        "from": RelationshipEndpointDetails,
        "to": RelationshipEndpointDetails,
        "cardinality": Cardinality,
        "confidence": Literal["high"],
        "evidence": list[str],
    },
)


class SuggestedRelationshipPage(TypedDict):
    items: list[SuggestedRelationship]
    truncated: bool


class AddRelationshipResult(TypedDict):
    created: bool
    relationship: RelationshipDetails


class RelatedTable(TypedDict):
    database: str
    table: str
    depth: int
    relationship: RelationshipDetails


class KeyFields(TypedDict):
    index: str
    fields: list[str]


class RelatedTableContext(TypedDict):
    database: str
    table: str
    description: str | None
    depth: int
    relationship_fields: list[str]
    key_fields: list[KeyFields]
    fields: NotRequired[list[SchemaDetails]]


class TableContextTable(TypedDict):
    database: str
    name: str
    description: str | None
    dump_name: str | None


class TableContext(TypedDict):
    table: TableContextTable
    fields: list[SchemaDetails]
    indexes: list[SchemaDetails]
    relationships: list[RelationshipDetails]
    related_tables: list[RelatedTableContext]
    related_tables_truncated: bool


# --------------------------------------------------------------------------- schema comparison

Change = TypedDict("Change", {"from": object, "to": object})
Rename = TypedDict("Rename", {"from": str, "to": str})


class AddedDetail(TypedDict):
    name: str
    classification: Classification
    reason: NotRequired[str]


class FieldDiff(TypedDict):
    name: str
    changes: dict[str, Change]
    classification: Classification
    reason: str
    recreated: NotRequired[bool]


class FieldsDiff(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    renamed: list[Rename]
    modified: list[FieldDiff]
    added_details: list[AddedDetail]
    removed_classification: Classification
    removed_reason: str
    renamed_classification: Classification
    renamed_reason: str


class IndexDiff(TypedDict):
    name: str
    recreated: NotRequired[bool]
    changes: dict[str, Change]
    classification: Classification
    reason: str


class PrimaryOrUniqueIndexes(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    modified: list[str]


class IndexesDiff(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    renamed: list[Rename]
    modified: list[IndexDiff]
    added_details: list[AddedDetail]
    removed_classification: Classification
    removed_reason: str
    primary_changed: bool
    primary_or_unique: PrimaryOrUniqueIndexes


class TableDiff(TypedDict):
    name: str
    fields: NotRequired[FieldsDiff]
    indexes: NotRequired[IndexesDiff]
    renamed_from: NotRequired[str]
    changes: NotRequired[dict[str, Change]]
    classification: NotRequired[Classification]
    reason: NotRequired[str]


class TablesDiff(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    renamed: list[Rename]
    modified: list[TableDiff]
    added_classification: Classification
    removed_classification: Classification
    removed_reason: str
    renamed_classification: Classification
    renamed_reason: str


class SequenceDiff(TypedDict):
    name: str
    changes: dict[str, Change]
    classification: Classification
    reason: str


class SequencesDiff(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    renamed: list[Rename]
    modified: list[SequenceDiff]
    added_classification: Classification
    removed_classification: Classification
    removed_reason: str


class DiffSource(TypedDict):
    mode: Literal["files", "git_refs"]
    base: str
    target: str


class DiffSummary(TypedDict):
    additive_changes: int
    potential_data_migrations: int
    breaking_changes: int


class SchemaDiff(TypedDict):
    database: str
    source: DiffSource
    tables: TablesDiff
    sequences: SequencesDiff
    summary: DiffSummary
    warnings: NotRequired[list[str]]
    delta_df: NotRequired[str]
