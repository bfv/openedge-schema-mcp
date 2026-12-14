"""MCP tools for querying the schema configured by openedge-project.json."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import asdict
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Annotated, Literal, cast

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .results import (
    AddRelationshipResult,
    Cardinality,
    DatabaseInfo,
    FieldMatch,
    FieldMatchPage,
    Page,
    RelatedTable,
    RelationshipDetails,
    SchemaDetails,
    SchemaDiff,
    SearchMatch,
    SearchMatchPage,
    SequenceInfo,
    SuggestedRelationshipPage,
    TableContext,
    TablePage,
    TableSummary,
)
from .schema import Field as SchemaField
from .schema import SchemaCatalog, schema_details
from .schema import Table as SchemaTable
from .schema_diff import compare_schema_files as _compare_schema_files
from .schema_diff import compare_schema_refs as _compare_schema_refs

INSTRUCTIONS = """\
Answers questions about OpenEdge database schemas from the .df files configured in openedge-project.json; \
it never connects to a database.

- Start with list_databases to get the database names the other tools expect.
- For one table, get_table_context gives fields, indexes and related tables in one call; describe_table \
gives only the table itself.
- To write a join, use find_relationship_path between the two tables, or find_relationships for one table. \
These only know relationships from the relationship catalog (schema-relations/<database>.json).
- suggest_relationships proposes candidates from field names and unique indexes. Review them before calling \
add_relationship, the only tool that writes to disk.
- List tools return {"items": [...], "truncated": bool}; when truncated is true, narrow the query or raise limit.
- compare_schema_files compares two .df files; compare_schema_refs compares one .df file across two Git refs. \
Both can return the delta .df that turns the base into the target."""

mcp = MCPServer(
    "OpenEdge Schema",
    version=package_version("openedge-schema-mcp"),
    instructions=INSTRUCTIONS,
)


_catalogs: dict[Path, SchemaCatalog] = {}


def allow_schema_files_outside_project() -> bool:
    """Whether OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT lets compare_schema_files read .df files outside the project."""
    return os.environ.get("OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT", "").strip().casefold() in {"1", "true", "yes"}


def catalog() -> SchemaCatalog:
    """Return one shared catalog per project file, so parsed .df files are reused across tool calls."""
    project_file = Path(os.environ.get("OPENEDGE_PROJECT_FILE", "openedge-project.json")).resolve()
    shared = _catalogs.get(project_file)
    if shared is None:
        shared = _catalogs.setdefault(project_file, SchemaCatalog(project_file))
    return shared


# Lets MCP clients auto-approve tools that only read the schema and the relationship catalog.
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

Database = Annotated[str, Field(description="Database name as configured in openedge-project.json.")]
Table = Annotated[str, Field(description="Table name (case-insensitive).")]
OptionalTable = Annotated[str | None, Field(description="Optional table name (case-insensitive) to filter on.")]
Direction = Literal["both", "outgoing", "incoming"]
Limit = Annotated[
    int,
    Field(ge=1, description="Maximum number of items to return; truncated is true when more matched."),
]
IncludeDefaults = Annotated[
    bool,
    Field(
        description=(
            'Also return attributes that are unset or at their default (such as can_read "*" or '
            "mandatory false); by default they are left out."
        )
    ),
]
DEFAULT_LIMIT = 100


def limited[T](items: Iterable[T], limit: int) -> Page[T]:
    """Return at most ``limit`` items as ``{"items": [...], "truncated": bool}``."""
    selected: list[T] = []
    truncated = False
    for item in items:
        if len(selected) == limit:
            truncated = True
            break
        selected.append(item)
    return {"items": selected, "truncated": truncated}


def table_summary(table: SchemaTable) -> TableSummary:
    """A list item for a table; a table without a description has no description key."""
    summary: TableSummary = {"name": table.name}
    if table.description is not None:
        summary["description"] = table.description
    return summary


def field_match(table: SchemaTable, table_field: SchemaField) -> FieldMatch:
    """A list item for a field; label and validation_expression are left out when unset."""
    match: FieldMatch = {"table": table.name, "field": table_field.name, "data_type": table_field.data_type}
    if table_field.label is not None:
        match["label"] = table_field.label
    if table_field.validation_expression is not None:
        match["validation_expression"] = table_field.validation_expression
    return match


@mcp.tool(annotations=READ_ONLY)
def list_databases() -> list[DatabaseInfo]:
    """List databases configured in openedge-project.json without exposing connection strings."""
    return catalog().databases()


@mcp.tool(annotations=READ_ONLY)
def list_tables(
    database: Database,
    pattern: Annotated[
        str | None, Field(description="Case-insensitive fragment of the table name; omit to list all tables.")
    ] = None,
    limit: Limit = DEFAULT_LIMIT,
) -> TablePage:
    """List tables and descriptions, optionally filtering by a case-insensitive name fragment.

    Returns {"items": [...], "truncated": bool}; a table without a description has no description key.
    """
    schema = catalog().schema(database)
    needle = pattern.casefold() if pattern else ""
    return limited((table_summary(item) for item in schema.tables.values() if needle in item.name.casefold()), limit)


@mcp.tool(annotations=READ_ONLY)
def describe_table(database: Database, table: Table, include_defaults: IncludeDefaults = False) -> SchemaDetails:
    """Return fields, indexes, and triggers for one table.

    Attributes that are unset or at their default are left out unless include_defaults is true.
    """
    return schema_details(catalog().schema(database).table(table), include_defaults)


@mcp.tool(annotations=READ_ONLY)
def get_table_context(
    database: Database,
    table: Table,
    relationship_depth: Annotated[
        int, Field(ge=1, description="How many relationship hops to follow from the table.")
    ] = 1,
    include_related_fields: Annotated[
        bool, Field(description="Include all fields of each related table, not only its relationship and key fields.")
    ] = False,
    max_related_tables: Annotated[int, Field(ge=1, description="Maximum number of related tables to return.")] = 20,
    include_defaults: IncludeDefaults = False,
) -> TableContext:
    """Return schema details and bounded configured-relationship context for one table.

    Field and index attributes that are unset or at their default are left out unless include_defaults is true.
    """
    return catalog().table_context(
        database,
        table,
        relationship_depth=relationship_depth,
        include_related_fields=include_related_fields,
        max_related_tables=max_related_tables,
        include_defaults=include_defaults,
    )


@mcp.tool(annotations=READ_ONLY)
def find_field(
    database: Database,
    field: Annotated[str, Field(description="Case-insensitive fragment of the field name.")],
    table: OptionalTable = None,
    limit: Limit = DEFAULT_LIMIT,
) -> FieldMatchPage:
    """Find fields by case-insensitive name, optionally within one table.

    Returns {"items": [...], "truncated": bool}; label and validation_expression are left out when unset.
    """
    schema = catalog().schema(database)
    tables = [schema.table(table)] if table else list(schema.tables.values())
    needle = field.casefold()
    return limited(
        (
            field_match(current_table, field_definition)
            for current_table in tables
            for field_definition in current_table.fields
            if needle in field_definition.name.casefold()
        ),
        limit,
    )


@mcp.tool(annotations=READ_ONLY)
def list_indexes(database: Database, table: Table) -> list[SchemaDetails]:
    """List indexes and ordered fields for a table; attributes at their default are left out."""
    return [schema_details(index) for index in catalog().schema(database).table(table).indexes]


@mcp.tool(annotations=READ_ONLY)
def list_sequences(database: Database) -> list[SequenceInfo]:
    """List sequences defined in the database schema."""
    return [cast(SequenceInfo, asdict(sequence)) for sequence in catalog().schema(database).sequences]


@mcp.tool(annotations=READ_ONLY)
def find_relationships(
    database: Database,
    table: OptionalTable = None,
    direction: Annotated[
        Direction,
        Field(description="With a table: relationships from it (outgoing), to it (incoming), or both."),
    ] = "both",
) -> list[RelationshipDetails]:
    """Find configured table relationships, optionally filtered by table and direction."""
    return catalog().relationships(database, table, direction)


@mcp.tool(annotations=READ_ONLY)
def get_related_tables(
    database: Database,
    table: Table,
    depth: Annotated[int, Field(ge=1, description="How many relationship hops to follow.")] = 1,
) -> list[RelatedTable]:
    """Return tables connected to one table by configured relationships."""
    return catalog().related_tables(database, table, depth)


@mcp.tool(annotations=READ_ONLY)
def find_relationship_path(
    from_database: Annotated[str, Field(description="Database of the start table.")],
    from_table: Annotated[str, Field(description="Start table (case-insensitive).")],
    to_database: Annotated[str, Field(description="Database of the end table.")],
    to_table: Annotated[str, Field(description="End table (case-insensitive).")],
    max_depth: Annotated[int, Field(ge=1, description="Maximum number of relationship hops in the path.")] = 4,
) -> list[RelationshipDetails]:
    """Find the shortest configured relationship path between two tables."""
    return catalog().relationship_path(from_database, from_table, to_database, to_table, max_depth=max_depth)


@mcp.tool(annotations=READ_ONLY)
def suggest_relationships(
    database: Database, table: OptionalTable = None, limit: Limit = DEFAULT_LIMIT
) -> SuggestedRelationshipPage:
    """Suggest local relationship candidates; review them before adding configuration.

    Returns {"items": [...], "truncated": bool}.
    """
    return limited(catalog().suggested_relationships(database, table), limit)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )
)
def add_relationship(
    database: Annotated[str, Field(description="Database of from_table; its relationship catalog file is updated.")],
    from_table: Annotated[str, Field(description="Table that holds the referencing fields.")],
    from_fields: Annotated[list[str], Field(description="Referencing fields in from_table, in order.")],
    to_table: Annotated[str, Field(description="Referenced table.")],
    to_fields: Annotated[
        list[str], Field(description="Referenced fields in to_table, matching from_fields by position.")
    ],
    to_database: Annotated[
        str | None, Field(description="Database of to_table when it differs from database; omit for the same one.")
    ] = None,
    cardinality: Annotated[Cardinality, Field(description="Cardinality from from_table to to_table.")] = "many-to-one",
    name: Annotated[str | None, Field(description="Optional relationship name.")] = None,
    description: Annotated[str | None, Field(description="Optional human-readable description.")] = None,
) -> AddRelationshipResult:
    """Validate and add a relationship to the configured JSON catalog.

    This tool writes to disk: it adds the relationship to the relationship catalog file of the database
    (by default schema-relations/<database>.json). The relationship is validated against the schema first.
    """
    return catalog().add_relationship(
        database,
        from_table,
        from_fields,
        to_table,
        to_fields,
        to_database=to_database,
        cardinality=cardinality,
        name=name,
        description=description,
    )


@mcp.tool(annotations=READ_ONLY)
def search_schema(
    database: Database,
    query: Annotated[
        str, Field(description="Case-insensitive text to find in table and field names, descriptions, labels and help.")
    ],
    limit: Limit = DEFAULT_LIMIT,
) -> SearchMatchPage:
    """Search table names, field names, descriptions, labels, and help text.

    Returns {"items": [...], "truncated": bool}.
    """
    needle = query.casefold()

    def matches() -> Iterable[SearchMatch]:
        for table in catalog().schema(database).tables.values():
            table_text = " ".join(filter(None, [table.name, table.description, table.dump_name])).casefold()
            if needle in table_text:
                yield {"kind": "table", "table": table.name, "name": table.name}
            for field_definition in table.fields:
                field_text = " ".join(
                    filter(None, [field_definition.name, field_definition.label, field_definition.help_text])
                ).casefold()
                if needle in field_text:
                    yield {"kind": "field", "table": table.name, "name": field_definition.name}

    return limited(matches(), limit)


_CompareDatabase = Annotated[
    str | None,
    Field(description="Database name used in the response. Defaults to the file name of the target .df."),
]
_IncludeDeltaDf = Annotated[
    bool,
    Field(
        description=(
            "Also return the Data Administration delta .df (as text in delta_df) that turns base into target. "
            "Its trailer declares cpstream=UTF-8 with a UTF-8 byte count: save it as UTF-8 without a BOM, "
            "keeping its line endings."
        )
    ),
]
_Renames = Annotated[
    list[str] | None,
    Field(
        description=(
            'Incremental-dump rename entries: "T,old,new", "F,table,old,new" (table as named in the target) '
            'or "S,old,new". Without an entry, an object missing from the target is dropped.'
        )
    ),
]
_UniqueIndexMode = Annotated[
    Literal["inactive", "active"],
    Field(
        description=(
            "Whether new unique indexes on existing tables are created inactive "
            "(then proutil -C idxbuild is required) or active."
        )
    ),
]


@mcp.tool(annotations=READ_ONLY)
def compare_schema_files(
    base_schema_file: Annotated[
        str, Field(description="Base (old) .df file inside the project directory; a relative path is relative to it.")
    ],
    target_schema_file: Annotated[
        str, Field(description="Target (new) .df file inside the project directory; a relative path is relative to it.")
    ],
    database: _CompareDatabase = None,
    include_delta_df: _IncludeDeltaDf = False,
    renames: _Renames = None,
    unique_index_mode: _UniqueIndexMode = "inactive",
) -> SchemaDiff:
    """Compare two .df schema files and classify the changes; optionally return a delta .df.

    Matching and the delta follow the OpenEdge incremental dump (prodict/dump/_dmpincr.p).
    """
    return _compare_schema_files(
        base_schema_file,
        target_schema_file,
        catalog().project_file.parent,
        database=database,
        include_delta_df=include_delta_df,
        renames=renames,
        unique_index_mode=unique_index_mode,
        allow_outside_project=allow_schema_files_outside_project(),
    )


@mcp.tool(annotations=READ_ONLY)
def compare_schema_refs(
    base_ref: Annotated[str, Field(description="Git ref (branch, tag or commit) of the base (old) schema.")],
    target_ref: Annotated[str, Field(description="Git ref (branch, tag or commit) of the target (new) schema.")],
    schema_file: Annotated[
        str,
        Field(description="The .df file to compare, relative to the project directory (no absolute path, no '..')."),
    ],
    database: _CompareDatabase = None,
    include_delta_df: _IncludeDeltaDf = False,
    renames: _Renames = None,
    unique_index_mode: _UniqueIndexMode = "inactive",
) -> SchemaDiff:
    """Compare one .df schema file across two Git refs and classify the changes; optionally return a delta .df.

    Reads the file from the Git repository that contains openedge-project.json, without changing the working
    tree. Matching and the delta follow the OpenEdge incremental dump (prodict/dump/_dmpincr.p).
    """
    return _compare_schema_refs(
        base_ref,
        target_ref,
        schema_file,
        catalog().project_file.parent,
        database=database,
        include_delta_df=include_delta_df,
        renames=renames,
        unique_index_mode=unique_index_mode,
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
