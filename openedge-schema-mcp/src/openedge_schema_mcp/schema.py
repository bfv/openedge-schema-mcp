"""Parse OpenEdge data-definition exports into a queryable schema model."""

from __future__ import annotations

import codecs
from dataclasses import MISSING, asdict, dataclass, field, fields as dataclass_fields, is_dataclass
from pathlib import Path
import json
import os
import re
import tempfile
import threading

from .df_parser import Property, Statement, parse_df_document, trailer_codepage


@dataclass
class Trigger:
    """A table or field trigger (TABLE-TRIGGER / FIELD-TRIGGER)."""

    event: str
    override: bool = False
    procedure: str | None = None
    crc: str | None = None


@dataclass
class Field:
    """A field as written by ``prodict/dump/_dmpdefs.p``."""

    name: str
    table: str
    data_type: str
    description: str | None = None
    format: str | None = None
    format_sa: str | None = None
    initial: str | None = None
    initial_sa: str | None = None
    label: str | None = None
    label_sa: str | None = None
    column_label: str | None = None
    column_label_sa: str | None = None
    help_text: str | None = None
    help_sa: str | None = None
    validation_expression: str | None = None
    validation_message: str | None = None
    validation_message_sa: str | None = None
    view_as: str | None = None
    can_read: str = "*"
    can_write: str = "*"
    position: int | None = None
    max_width: int | None = None
    extent: int = 0
    decimals: int | None = None
    length: int | None = None
    order: int | None = None
    mandatory: bool = False
    case_sensitive: bool = False
    lob_area: str | None = None
    lob_bytes: int | None = None
    lob_size: str | None = None
    clob_codepage: str | None = None
    clob_collation: str | None = None
    clob_type: int | None = None
    triggers: list[Trigger] = field(default_factory=list)


@dataclass
class IndexField:
    """One component of an index (INDEX-FIELD)."""

    name: str
    ascending: bool = True
    abbreviated: bool = False
    unsorted: bool = False


@dataclass
class Index:
    name: str
    table: str
    fields: list[str] = field(default_factory=list)
    primary: bool = False
    unique: bool = False
    active: bool = True
    word: bool = False
    area: str | None = None
    description: str | None = None
    is_local: bool = False
    components: list[IndexField] = field(default_factory=list)


@dataclass
class Table:
    name: str
    description: str | None = None
    dump_name: str | None = None
    triggers: list[Trigger] = field(default_factory=list)
    fields: list[Field] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    area: str | None = None
    label: str | None = None
    label_sa: str | None = None
    validation_expression: str | None = None
    validation_message: str | None = None
    validation_message_sa: str | None = None
    can_create: str = "*"
    can_read: str = "*"
    can_write: str = "*"
    can_delete: str = "*"
    can_dump: str = "*"
    can_load: str = "*"
    frozen: bool = False
    hidden: bool = False
    category: str | None = None
    file_misc26: str | None = None
    multitenant: bool = False
    is_partitioned: bool = False
    sql_table: bool = False

    def field(self, field_name: str) -> Field | None:
        return next((item for item in self.fields if item.name.casefold() == field_name.casefold()), None)

    def index(self, index_name: str) -> Index | None:
        return next((item for item in self.indexes if item.name.casefold() == index_name.casefold()), None)

    @property
    def primary_index(self) -> Index | None:
        return next((item for item in self.indexes if item.primary), None)


@dataclass
class Sequence:
    name: str
    initial: str | None = None
    increment: str | None = None
    minimum: str | None = None
    maximum: str | None = None
    cycle_on_limit: bool = False
    multitenant: bool = False


@dataclass(frozen=True)
class RelationshipEndpoint:
    database: str
    table: str
    fields: list[str]


@dataclass(frozen=True)
class Relationship:
    from_endpoint: RelationshipEndpoint
    to_endpoint: RelationshipEndpoint
    cardinality: str
    name: str | None = None
    description: str | None = None


@dataclass
class DatabaseSchema:
    name: str
    schema_file: Path
    tables: dict[str, Table] = field(default_factory=dict)
    sequences: list[Sequence] = field(default_factory=list)
    definitions: dict[tuple[str, ...], str] = field(default_factory=dict)
    unparsed: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    line_ending: str = "\n"
    codepage: str | None = None

    def table(self, table_name: str) -> Table:
        found = self.find_table(table_name)
        if found is None:
            raise ValueError(f"Table '{table_name}' was not found in database '{self.name}'.")
        return found

    def find_table(self, table_name: str) -> Table | None:
        table = self.tables.get(table_name)
        if table is not None:
            return table
        return next((item for name, item in self.tables.items() if name.casefold() == table_name.casefold()), None)

    def sequence(self, sequence_name: str) -> Sequence | None:
        return next((item for item in self.sequences if item.name.casefold() == sequence_name.casefold()), None)


class SchemaCatalog:
    """Loads project database definitions and their exported schemas."""

    def __init__(self, project_file: Path | str | None = None) -> None:
        self.project_file = Path(project_file or "openedge-project.json").resolve()
        # Parsed schemas keyed by database and .df path, with the file signature they were parsed from.
        self._schemas: dict[tuple[str, Path], tuple[tuple[int, int], DatabaseSchema]] = {}
        self._schemas_lock = threading.Lock()
        # The project file contents, with the file signature they were read from.
        self._project_cache: tuple[tuple[int, int], dict[str, object]] | None = None
        # Validated relationships, valid while the relationship files and the schemas they refer to are unchanged.
        self._relationships_cache: _RelationshipCache | None = None
        self._relationships_lock = threading.RLock()

    def databases(self) -> list[dict[str, object]]:
        project = self._project()
        return [
            {
                "name": connection["name"],
                "schema_file": str(self._schema_path(connection)),
                "aliases": connection.get("aliases", []),
            }
            for connection in project.get("dbConnections", [])
        ]

    def schema(self, database_name: str) -> DatabaseSchema:
        """Return the parsed schema, parsing the .df again only when the file has changed."""
        connection = self._connection(database_name)
        schema_path = self._schema_path(connection)
        key = (connection["name"].casefold(), schema_path)
        signature = _file_signature(schema_path)
        with self._schemas_lock:
            cached = self._schemas.get(key)
            if cached is not None and signature is not None and cached[0] == signature:
                return cached[1]
            schema = parse_df(database_name=connection["name"], schema_file=schema_path)
            if signature is not None:
                self._schemas[key] = (signature, schema)
            return schema

    def relationships(
        self, database_name: str, table_name: str | None = None, direction: str = "both"
    ) -> list[dict[str, object]]:
        if direction not in {"both", "outgoing", "incoming"}:
            raise ValueError("direction must be 'both', 'outgoing', or 'incoming'.")

        database = self.schema(database_name).name
        relationships = self._load_relationships()
        return [
            relationship_details(relationship)
            for relationship in relationships
            if _relationship_matches(relationship, database, table_name, direction)
        ]

    def related_tables(self, database_name: str, table_name: str, depth: int = 1) -> list[dict[str, object]]:
        if depth < 1:
            raise ValueError("depth must be at least 1.")

        source_database = self.schema(database_name).name
        source_table = self.schema(source_database).table(table_name).name
        frontier = {(source_database.casefold(), source_table.casefold())}
        visited = set(frontier)
        related: list[dict[str, object]] = []

        relationships = self._load_relationships()
        for current_depth in range(1, depth + 1):
            next_frontier: set[tuple[str, str]] = set()
            for relationship in relationships:
                endpoints = (relationship.from_endpoint, relationship.to_endpoint)
                for endpoint, other_endpoint in (endpoints, endpoints[::-1]):
                    if (endpoint.database.casefold(), endpoint.table.casefold()) not in frontier:
                        continue
                    other_key = (other_endpoint.database.casefold(), other_endpoint.table.casefold())
                    if other_key in visited:
                        continue
                    visited.add(other_key)
                    next_frontier.add(other_key)
                    related.append(
                        {
                            "database": other_endpoint.database,
                            "table": other_endpoint.table,
                            "depth": current_depth,
                            "relationship": relationship_details(relationship),
                        }
                    )
            frontier = next_frontier
            if not frontier:
                break
        return related

    def table_context(
        self,
        database_name: str,
        table_name: str,
        relationship_depth: int = 1,
        include_related_fields: bool = False,
        max_related_tables: int = 20,
        include_defaults: bool = False,
    ) -> dict[str, object]:
        """Return bounded schema and configured-relationship context for one table.

        Field and index details leave out attributes that are unset or at their default, unless
        ``include_defaults`` is set (see ``schema_details``).
        """
        if max_related_tables < 1:
            raise ValueError("max_related_tables must be at least 1.")

        schema = self.schema(database_name)
        table = schema.table(table_name)
        related = self.related_tables(schema.name, table.name, relationship_depth)
        included_related = related[:max_related_tables]

        related_tables: list[dict[str, object]] = []
        for related_table in included_related:
            related_schema = self.schema(str(related_table["database"]))
            related_definition = related_schema.table(str(related_table["table"]))
            relationship = related_table["relationship"]
            related_endpoint = next(
                endpoint
                for endpoint in (relationship["from"], relationship["to"])
                if endpoint["database"].casefold() == related_schema.name.casefold()
                and endpoint["table"].casefold() == related_definition.name.casefold()
            )
            details: dict[str, object] = {
                "database": related_schema.name,
                "table": related_definition.name,
                "description": related_definition.description,
                "depth": related_table["depth"],
                "relationship_fields": related_endpoint["fields"],
                "key_fields": [
                    {"index": index.name, "fields": index.fields}
                    for index in related_definition.indexes
                    if index.primary or index.unique
                ],
            }
            if include_related_fields:
                details["fields"] = [schema_details(field, include_defaults) for field in related_definition.fields]
            related_tables.append(details)

        return {
            "table": {
                "database": schema.name,
                "name": table.name,
                "description": table.description,
                "dump_name": table.dump_name,
            },
            "fields": [schema_details(field, include_defaults) for field in table.fields],
            "indexes": [schema_details(index, include_defaults) for index in table.indexes],
            "relationships": [entry["relationship"] for entry in included_related],
            "related_tables": related_tables,
            "related_tables_truncated": len(related) > len(included_related),
        }

    def relationship_path(
        self,
        from_database: str,
        from_table: str,
        to_database: str,
        to_table: str,
        max_depth: int = 4,
    ) -> list[dict[str, object]]:
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1.")

        start = self._table_key(from_database, from_table)
        target = self._table_key(to_database, to_table)
        if start == target:
            return []

        neighbours = self._relationship_index()
        paths: list[tuple[tuple[str, str], list[Relationship]]] = [(start, [])]
        visited = {start}
        for _ in range(max_depth):
            next_paths: list[tuple[tuple[str, str], list[Relationship]]] = []
            for endpoint, path in paths:
                for relationship, other_key in neighbours.get(endpoint, ()):
                    if other_key in visited:
                        continue
                    next_path = [*path, relationship]
                    if other_key == target:
                        return [relationship_details(item) for item in next_path]
                    visited.add(other_key)
                    next_paths.append((other_key, next_path))
            paths = next_paths
            if not paths:
                break
        return []

    def suggested_relationships(self, database_name: str, table_name: str | None = None) -> list[dict[str, object]]:
        source_schema = self.schema(database_name)
        source_tables = [source_schema.table(table_name)] if table_name else source_schema.tables.values()
        # Fields that are the only component of a unique index, by name, in table order.
        unique_keys: dict[str, list[tuple[Table, Field]]] = {}
        for target_table in source_schema.tables.values():
            single_field_keys = {
                index.fields[0].casefold() for index in target_table.indexes if index.unique and len(index.fields) == 1
            }
            for target_field in target_table.fields:
                if target_field.name.casefold() in single_field_keys:
                    unique_keys.setdefault(target_field.name.casefold(), []).append((target_table, target_field))
        suggestions: list[dict[str, object]] = []
        for source_table in source_tables:
            for source_field in source_table.fields:
                for target_table, target_field in unique_keys.get(source_field.name.casefold(), ()):
                    if target_table.name.casefold() == source_table.name.casefold():
                        continue
                    if target_field.data_type.casefold() != source_field.data_type.casefold():
                        continue
                    suggestions.append(
                        {
                            "from": {
                                "database": source_schema.name,
                                "table": source_table.name,
                                "fields": [source_field.name],
                            },
                            "to": {
                                "database": source_schema.name,
                                "table": target_table.name,
                                "fields": [target_field.name],
                            },
                            "cardinality": "many-to-one",
                            "confidence": "high",
                            "evidence": [
                                "matching field name and data type",
                                "target field is a single-field unique index",
                            ],
                        }
                    )
        return suggestions

    def add_relationship(
        self,
        database_name: str,
        from_table: str,
        from_fields: list[str],
        to_table: str,
        to_fields: list[str],
        to_database: str | None = None,
        cardinality: str = "many-to-one",
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, object]:
        database = self.schema(database_name).name
        target_database = self.schema(to_database or database).name
        entry: dict[str, object] = {
            "from": {"table": from_table, "fields": from_fields},
            "to": {"table": to_table, "fields": to_fields},
            "cardinality": cardinality,
        }
        if target_database.casefold() != database.casefold():
            entry["to"]["database"] = target_database
        if name is not None:
            entry["name"] = name
        if description is not None:
            entry["description"] = description

        relations_file = self._relationships_directory() / f"{database}.json"
        relationship = self._parse_relationship(entry, database, relations_file)
        # Hold the lock from the duplicate check to the write, so concurrent calls cannot overwrite each other.
        with self._relationships_lock:
            for existing_relationship in self._load_relationships():
                if _same_relationship(existing_relationship, relationship):
                    return {"created": False, "relationship": relationship_details(existing_relationship)}

            document = self._relationship_document(relations_file, database)
            document["relationships"].append(entry)
            self._write_relationship_document(relations_file, document)
        return {"created": True, "relationship": relationship_details(relationship)}

    def _project(self) -> dict[str, object]:
        """Return the project file contents, reading the file again only when it has changed."""
        signature = _file_signature(self.project_file)
        cached = self._project_cache
        if cached is not None and signature is not None and cached[0] == signature:
            return cached[1]
        try:
            project = json.loads(self.project_file.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise ValueError(f"OpenEdge project file was not found: {self.project_file}") from error
        except json.JSONDecodeError as error:
            raise ValueError(f"OpenEdge project file is not valid JSON: {self.project_file}") from error
        if not isinstance(project, dict):
            raise ValueError(f"OpenEdge project file does not contain a JSON object: {self.project_file}")
        connections = project.get("dbConnections", [])
        if not isinstance(connections, list):
            raise ValueError(f"dbConnections in {self.project_file} is not a list.")
        for position, connection in enumerate(connections):
            if not isinstance(connection, dict):
                raise ValueError(f"dbConnections[{position}] in {self.project_file} is not an object.")
            if "name" not in connection:
                raise ValueError(f'dbConnections[{position}] in {self.project_file} has no "name".')
            if not isinstance(connection["name"], str):
                raise ValueError(f'dbConnections[{position}] in {self.project_file} has a "name" that is not a string.')
        if signature is not None:
            self._project_cache = (signature, project)
        return project

    def _connection(self, database_name: str) -> dict[str, object]:
        for connection in self._project().get("dbConnections", []):
            if connection["name"].casefold() == database_name.casefold():
                return connection
        raise ValueError(f"Database '{database_name}' is not configured in {self.project_file.name}.")

    def _schema_path(self, connection: dict[str, object]) -> Path:
        schema_file = connection.get("schemaFile")
        if not schema_file:
            raise ValueError(f"Database '{connection['name']}' has no schemaFile configured.")
        return (self.project_file.parent / str(schema_file)).resolve()

    def _table_key(self, database_name: str, table_name: str) -> tuple[str, str]:
        database = self.schema(database_name).name
        table = self.schema(database).table(table_name).name
        return (database.casefold(), table.casefold())

    def _load_relationships(self) -> list[Relationship]:
        return self._relationship_cache().relationships

    def _relationship_index(self) -> dict[tuple[str, str], list[tuple[Relationship, tuple[str, str]]]]:
        return self._relationship_cache().neighbours

    def _relationship_cache(self) -> _RelationshipCache:
        """Return the validated relationships, reading the files again only when they or their schemas changed."""
        relations_directory = self._relationships_directory()
        files = sorted(relations_directory.glob("*.json")) if relations_directory.is_dir() else []
        signatures = tuple((path, _file_signature(path)) for path in files)
        with self._relationships_lock:
            cached = self._relationships_cache
            if (
                cached is not None
                and cached.directory == relations_directory
                and cached.files == signatures
                and all(self.schema(name) is schema for name, schema in cached.schemas.items())
            ):
                return cached
            schemas: dict[str, DatabaseSchema] = {}
            relationships = self._read_relationship_files(files, schemas)
            neighbours: dict[tuple[str, str], list[tuple[Relationship, tuple[str, str]]]] = {}
            for relationship in relationships:
                for current, other in (
                    (relationship.from_endpoint, relationship.to_endpoint),
                    (relationship.to_endpoint, relationship.from_endpoint),
                ):
                    neighbours.setdefault((current.database.casefold(), current.table.casefold()), []).append(
                        (relationship, (other.database.casefold(), other.table.casefold()))
                    )
            cache = _RelationshipCache(relations_directory, signatures, schemas, relationships, neighbours)
            if all(signature is not None for _, signature in signatures):
                self._relationships_cache = cache
            return cache

    def _read_relationship_files(self, files: list[Path], schemas: dict[str, DatabaseSchema]) -> list[Relationship]:
        relationships: list[Relationship] = []
        for relations_file in files:
            try:
                document = json.loads(relations_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as error:
                raise ValueError(f"Relationship file is not valid JSON: {relations_file}") from error
            default_database = document.get("database")
            if not isinstance(default_database, str):
                raise ValueError(f"Relationship file has no database: {relations_file}")
            entries = document.get("relationships")
            if not isinstance(entries, list):
                raise ValueError(f"Relationship file has no relationships array: {relations_file}")
            for entry in entries:
                relationships.append(self._parse_relationship(entry, default_database, relations_file, schemas))
        return relationships

    def _relationships_directory(self) -> Path:
        configured_directory = os.environ.get("OPENEDGE_SCHEMA_RELATIONS_DIR")
        if configured_directory is None:
            configured_directory = self._project().get("schemaRelationsDirectory", "schema-relations")
        if not isinstance(configured_directory, str):
            raise ValueError("schemaRelationsDirectory must be a string.")
        return (self.project_file.parent / configured_directory).resolve()

    def _relationship_document(self, relations_file: Path, database_name: str) -> dict[str, object]:
        if not relations_file.exists():
            return {"database": database_name, "relationships": []}
        try:
            document = json.loads(relations_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError(f"Relationship file is not valid JSON: {relations_file}") from error
        if not isinstance(document, dict) or not isinstance(document.get("relationships"), list):
            raise ValueError(f"Relationship file has no relationships array: {relations_file}")
        configured_database = document.get("database")
        if not isinstance(configured_database, str) or configured_database.casefold() != database_name.casefold():
            raise ValueError(f"Relationship file database does not match '{database_name}': {relations_file}")
        return document

    def _write_relationship_document(self, relations_file: Path, document: dict[str, object]) -> None:
        """Write the document atomically, keeping the indentation and line endings of an existing file."""
        try:
            existing_text = relations_file.read_bytes().decode("utf-8")
        except FileNotFoundError:
            existing_text = None
        indent: str | int = 2 if existing_text is None else _json_indent(existing_text)
        newline = "\r\n" if existing_text is not None and "\r\n" in existing_text else "\n"
        relations_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline=newline,
            dir=relations_file.parent,
            prefix=f".{relations_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            try:
                json.dump(document, temporary_file, indent=indent, ensure_ascii=False)
                temporary_file.write("\n")
            except BaseException:
                temporary_file.close()
                temporary_path.unlink(missing_ok=True)
                raise
        try:
            temporary_path.replace(relations_file)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise

    def _parse_relationship(
        self,
        entry: object,
        default_database: str,
        relations_file: Path,
        schemas: dict[str, DatabaseSchema] | None = None,
    ) -> Relationship:
        if not isinstance(entry, dict):
            raise ValueError(f"Relationship must be an object in {relations_file}")
        cardinality = entry.get("cardinality")
        if cardinality not in {"many-to-one", "one-to-one", "many-to-many"}:
            raise ValueError(f"Relationship has an invalid cardinality in {relations_file}")
        relationship = Relationship(
            from_endpoint=self._parse_endpoint(entry.get("from"), default_database, relations_file, schemas),
            to_endpoint=self._parse_endpoint(entry.get("to"), default_database, relations_file, schemas),
            cardinality=cardinality,
            name=entry.get("name"),
            description=entry.get("description"),
        )
        if len(relationship.from_endpoint.fields) != len(relationship.to_endpoint.fields):
            raise ValueError(f"Relationship field counts do not match in {relations_file}")
        return relationship

    def _parse_endpoint(
        self,
        endpoint: object,
        default_database: str,
        relations_file: Path,
        schemas: dict[str, DatabaseSchema] | None = None,
    ) -> RelationshipEndpoint:
        if not isinstance(endpoint, dict):
            raise ValueError(f"Relationship endpoint must be an object in {relations_file}")
        database_name = endpoint.get("database", default_database)
        table_name = endpoint.get("table")
        field_names = endpoint.get("fields")
        if (
            not isinstance(database_name, str)
            or not isinstance(table_name, str)
            or not (
                isinstance(field_names, list) and all(isinstance(field, str) for field in field_names) and field_names
            )
        ):
            raise ValueError(f"Relationship endpoint is invalid in {relations_file}")
        # Remember which schema each endpoint was checked against, so a changed .df invalidates the cache.
        schema = schemas.get(database_name.casefold()) if schemas is not None else None
        if schema is None:
            schema = self.schema(database_name)
            if schemas is not None:
                schemas[database_name.casefold()] = schema
        table = schema.table(table_name)
        actual_fields = {field.name.casefold(): field.name for field in table.fields}
        try:
            fields = [actual_fields[field.casefold()] for field in field_names]
        except KeyError as error:
            raise ValueError(f"Relationship field was not found in {table.name} ({relations_file})") from error
        return RelationshipEndpoint(database=schema.name, table=table.name, fields=fields)


@dataclass
class _RelationshipCache:
    directory: Path
    files: tuple[tuple[Path, tuple[int, int] | None], ...]
    # The schema each database name in the files resolved to when the relationships were validated.
    schemas: dict[str, DatabaseSchema]
    relationships: list[Relationship]
    # For each (database, table), its relationships in file order and the table at their other end.
    neighbours: dict[tuple[str, str], list[tuple[Relationship, tuple[str, str]]]]


def _json_indent(text: str) -> str | int:
    """Return the indentation used in a JSON text: a tab, a number of spaces, or 2 when it cannot be detected."""
    match = re.search(r"[\[{][ \t]*\r?\n([ \t]+)\S", text)
    if match is None:
        return 2
    whitespace = match.group(1)
    if whitespace.startswith("\t"):
        return "\t"
    return len(whitespace)


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def parse_df(database_name: str, schema_file: Path | str) -> DatabaseSchema:
    """Parse the schema objects represented by OpenEdge ADD statements."""
    schema_path = Path(schema_file)
    try:
        text = _read_df_text(schema_path)
    except FileNotFoundError as error:
        raise ValueError(f"Schema file was not found: {schema_path}") from error
    return _parse_df_text(database_name, schema_path, text)


def parse_df_contents(database_name: str, contents: bytes, schema_file: Path | str) -> DatabaseSchema:
    """Parse schema bytes obtained from a source other than the filesystem."""
    schema_path = Path(schema_file)
    return _parse_df_text(database_name, schema_path, _decode_df_text(contents, schema_path))


def _parse_df_text(database_name: str, schema_path: Path, text: str) -> DatabaseSchema:
    document = parse_df_document(text)
    schema = DatabaseSchema(
        name=database_name,
        schema_file=schema_path,
        line_ending=document.line_ending,
        codepage=document.trailer.get("cpstream"),
    )
    for statement in document.statements:
        _apply_statement(schema, statement)
    return schema


def _definition_key(kind: str, *names: str) -> tuple[str, ...]:
    return (kind, *(name.casefold() for name in names))


def _apply_statement(schema: DatabaseSchema, statement: Statement) -> None:
    """Apply one statement to the model, following the loader's keyword handling."""
    kind = statement.object_type
    name = statement.name
    if kind in {"DATABASE", "CONSTRAINT"} or name is None:
        return
    if kind == "SEQUENCE":
        _apply_sequence_statement(schema, statement, name)
        return
    if kind == "TABLE":
        _apply_table_statement(schema, statement, name)
        return
    table = schema.find_table(statement.owner or "")
    if table is None:
        return
    if kind == "FIELD":
        _apply_field_statement(schema, table, statement, name)
    elif kind == "INDEX":
        _apply_index_statement(schema, table, statement, name)


def _apply_table_statement(schema: DatabaseSchema, statement: Statement, name: str) -> None:
    existing = schema.find_table(name)
    if statement.action == "DROP":
        if existing is not None:
            del schema.tables[existing.name]
        return
    if statement.action == "RENAME":
        if existing is not None and statement.new_name:
            del schema.tables[existing.name]
            existing.name = statement.new_name
            for item in existing.fields:
                item.table = statement.new_name
            for item in existing.indexes:
                item.table = statement.new_name
            schema.tables[existing.name] = existing
        return
    if statement.action == "ADD":
        existing = Table(name=name)
        schema.tables[name] = existing
        schema.definitions[_definition_key("table", name)] = statement.source
    elif existing is None:
        return
    unparsed: list[str] = []
    for item in statement.properties:
        if not _set_table_property(existing, item):
            unparsed.append(_property_text(item))
    if unparsed:
        schema.unparsed.setdefault(_definition_key("table", existing.name), []).extend(unparsed)


def _set_table_property(table: Table, item: Property) -> bool:
    keyword, value = item.keyword, item.value
    simple = {
        "DESCRIPTION": "description",
        "DESC": "description",
        "DUMP-NAME": "dump_name",
        "LABEL": "label",
        "LABEL-SA": "label_sa",
        "VALEXP": "validation_expression",
        "VALMSG": "validation_message",
        "VALMSG-SA": "validation_message_sa",
        "CAN-CREATE": "can_create",
        "CAN-INSERT": "can_create",
        "CAN-READ": "can_read",
        "CAN-SELECT": "can_read",
        "CAN-WRITE": "can_write",
        "CAN-UPDATE": "can_write",
        "CAN-DELETE": "can_delete",
        "CAN-DUMP": "can_dump",
        "CAN-LOAD": "can_load",
        "CATEGORY": "category",
        "FILE-MISC26": "file_misc26",
        "AREA": "area",
    }
    if keyword in simple:
        if keyword == "VALEXP" and value is not None:
            value = value.strip()
        setattr(table, simple[keyword], value)
    elif keyword in {"FROZEN", "HIDDEN"}:
        setattr(table, keyword.casefold(), value == "yes")
    elif keyword == "MULTITENANT":
        table.multitenant = _optional_flag(value)
    elif keyword == "IS-PARTITIONED":
        table.is_partitioned = _optional_flag(value)
    elif keyword == "NO-DEFAULT-AREA":
        table.area = None
    elif keyword == "TYPE":
        table.sql_table = (value or "").upper() == "SQL"
    elif keyword in {"TABLE-TRIGGER", "FILE-TRIGGER"}:
        _set_trigger(table.triggers, item)
    else:
        return False
    return True


def _apply_field_statement(schema: DatabaseSchema, table: Table, statement: Statement, name: str) -> None:
    existing = table.field(name)
    if statement.action == "DROP":
        if existing is not None:
            table.fields.remove(existing)
            for index in list(table.indexes):
                if any(component.casefold() == existing.name.casefold() for component in index.fields):
                    table.indexes.remove(index)
        return
    if statement.action == "RENAME":
        if existing is not None and statement.new_name:
            for index in table.indexes:
                index.fields = [statement.new_name if item == existing.name else item for item in index.fields]
                for component in index.components:
                    if component.name == existing.name:
                        component.name = statement.new_name
            existing.name = statement.new_name
        return
    if statement.action == "ADD":
        existing = Field(name=name, table=table.name, data_type="")
        table.fields.append(existing)
        schema.definitions[_definition_key("field", table.name, name)] = statement.source
    elif existing is None:
        return
    unparsed: list[str] = []
    for item in statement.properties:
        if not _set_field_property(existing, item):
            unparsed.append(_property_text(item))
    if unparsed:
        schema.unparsed.setdefault(_definition_key("field", table.name, existing.name), []).extend(unparsed)


def _set_field_property(target: Field, item: Property) -> bool:
    keyword, value = item.keyword, item.value
    simple = {
        "DESCRIPTION": "description",
        "DESC": "description",
        "FORMAT": "format",
        "FORMAT-SA": "format_sa",
        "INITIAL": "initial",
        "DEFAULT": "initial",
        "INITIAL-SA": "initial_sa",
        "LABEL": "label",
        "LABEL-SA": "label_sa",
        "COLUMN-LABEL": "column_label",
        "COLUMN-LABEL-SA": "column_label_sa",
        "HELP": "help_text",
        "HELP-SA": "help_sa",
        "VALEXP": "validation_expression",
        "VALMSG": "validation_message",
        "VALMSG-SA": "validation_message_sa",
        "VIEW-AS": "view_as",
        "CAN-READ": "can_read",
        "CAN-SELECT": "can_read",
        "CAN-WRITE": "can_write",
        "CAN-UPDATE": "can_write",
        "LOB-AREA": "lob_area",
        "LOB-SIZE": "lob_size",
        "CLOB-CODEPAGE": "clob_codepage",
        "CLOB-COLLATION": "clob_collation",
    }
    integers = {
        "POSITION": "position",
        "EXTENT": "extent",
        "DECIMALS": "decimals",
        "LENGTH": "length",
        "SCALE": "length",
        "ORDER": "order",
        "CLOB-TYPE": "clob_type",
    }
    if keyword in {"AS", "TYPE"}:
        data_type = value or ""
        target.data_type = {"boolean": "logical", "dbkey": "recid"}.get(data_type.casefold(), data_type)
    elif keyword in simple:
        setattr(target, simple[keyword], value)
    elif keyword in integers:
        number = _integer(value)
        setattr(target, integers[keyword], 0 if keyword == "EXTENT" and number is None else number)
    elif keyword in {"MAX-WIDTH", "SQL-WIDTH"}:
        target.max_width = _integer(value)
    elif keyword == "LOB-BYTES":
        target.lob_bytes = _integer(value)
    elif keyword.startswith("MAND"):
        target.mandatory = value == "yes"
    elif keyword in {"NULL", "NULL-ALLOWED"} or keyword.startswith("NULL-A"):
        target.mandatory = value == "no"
    elif keyword.startswith("CASE-SENS"):
        target.case_sensitive = value == "yes"
    elif keyword == "FIELD-TRIGGER":
        _set_trigger(target.triggers, item)
    else:
        return False
    return True


def _apply_index_statement(schema: DatabaseSchema, table: Table, statement: Statement, name: str) -> None:
    existing = table.index(name)
    if statement.action == "DROP":
        if existing is not None:
            table.indexes.remove(existing)
        return
    if statement.action == "RENAME":
        if existing is not None and statement.new_name:
            existing.name = statement.new_name
        return
    if statement.action == "UPDATE" and "PRIMARY" in statement.flags:
        if existing is not None:
            for index in table.indexes:
                index.primary = index is existing
        return
    if statement.action == "UPDATE" and "INACTIVE" in statement.flags and existing is not None:
        existing.active = False
    if statement.action == "ADD":
        existing = Index(name=name, table=table.name)
        table.indexes.append(existing)
        schema.definitions[_definition_key("index", table.name, name)] = statement.source
        for flag in statement.flags:
            _set_index_property(table, existing, Property(flag, "yes"))
    elif existing is None:
        return
    unparsed: list[str] = []
    for item in statement.properties:
        if not _set_index_property(table, existing, item):
            unparsed.append(_property_text(item))
    if unparsed:
        schema.unparsed.setdefault(_definition_key("index", table.name, existing.name), []).extend(unparsed)


def _set_index_property(table: Table, index: Index, item: Property) -> bool:
    keyword, value = item.keyword, item.value
    if keyword == "UNIQUE":
        index.unique = value == "yes"
    elif keyword == "INACTIVE":
        index.active = value == "no"
    elif keyword == "PRIMARY":
        for other in table.indexes:
            other.primary = other is index
    elif keyword == "WORD":
        index.word = value == "yes"
    elif keyword == "AREA":
        index.area = value
    elif keyword in {"DESCRIPTION", "DESC"}:
        index.description = value
    elif keyword == "IS-LOCAL":
        index.is_local = _optional_flag(value)
    elif keyword in {"INDEX-FIELD", "KEY-FIELD"}:
        if not item.arguments or item.arguments[0].value is None:
            return True
        options = [argument.word for argument in item.arguments[1:]]
        component = IndexField(
            name=item.arguments[0].value,
            ascending=not any(option.startswith("DESC") for option in options),
            abbreviated=any(option.startswith("ABBR") for option in options),
            unsorted=any(option.startswith("UNSO") for option in options),
        )
        index.components.append(component)
        index.fields.append(component.name)
    else:
        return False
    return True


def _apply_sequence_statement(schema: DatabaseSchema, statement: Statement, name: str) -> None:
    existing = schema.sequence(name)
    if statement.action == "DROP":
        if existing is not None:
            schema.sequences.remove(existing)
        return
    if statement.action == "RENAME":
        if existing is not None and statement.new_name:
            existing.name = statement.new_name
        return
    if statement.action == "ADD":
        existing = Sequence(name=name)
        schema.sequences.append(existing)
        schema.definitions[_definition_key("sequence", name)] = statement.source
    elif existing is None:
        return
    for item in statement.properties:
        keyword, value = item.keyword, item.value
        if keyword == "INITIAL":
            existing.initial = value
        elif keyword == "INCREMENT":
            existing.increment = value
        elif keyword == "MIN-VAL":
            existing.minimum = value
        elif keyword == "MAX-VAL":
            existing.maximum = value
        elif keyword == "CYCLE-ON-LIMIT":
            existing.cycle_on_limit = (value or "").casefold() == "yes"
        elif keyword == "MULTITENANT":
            existing.multitenant = _optional_flag(value)


def _set_trigger(triggers: list[Trigger], item: Property) -> None:
    arguments = item.arguments
    if not arguments or arguments[0].value is None:
        return
    event = arguments[0].value
    existing = next((trigger for trigger in triggers if trigger.event == event), None)
    mode = arguments[1].word if len(arguments) > 1 else ""
    if mode in {"DELETE", "DROP", "REMOVE"}:
        if existing is not None:
            triggers.remove(existing)
        return
    if existing is None:
        existing = Trigger(event=event)
        triggers.append(existing)
    if mode in {"OVERRIDE", "NO-OVERRIDE"}:
        existing.override = mode == "OVERRIDE"
    for position in range(2, len(arguments) - 1):
        word = arguments[position].word
        if word == "PROCEDURE":
            existing.procedure = arguments[position + 1].value
        elif word == "CRC":
            existing.crc = arguments[position + 1].value


def _optional_flag(value: str | None) -> bool:
    return value is None or value == "" or value.casefold() in {"yes", "true"}


def _integer(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _property_text(item: Property) -> str:
    keyword = ("NOT-" if item.negated else "") + item.keyword
    if not item.arguments:
        return keyword
    return f"{keyword} {item.text}"


def table_details(table: Table, include_defaults: bool = False) -> dict[str, object]:
    return schema_details(table, include_defaults)


def schema_details(item: object, include_defaults: bool = False) -> dict[str, object]:
    """Convert a schema dataclass (table, field, index, ...) to a dict for tool output.

    Unless ``include_defaults`` is set, attributes that are ``None`` or equal to their dataclass
    default (``can_read: "*"``, ``mandatory: false``, empty ``triggers``, ...) are left out, also in
    nested dataclasses, so responses only carry what the .df actually sets. Attributes without a
    default (such as ``name``) are always kept.
    """
    if include_defaults:
        return asdict(item)
    details: dict[str, object] = {}
    for definition in dataclass_fields(item):
        value = getattr(item, definition.name)
        if value is None:
            continue
        if definition.default is not MISSING and value == definition.default:
            continue
        if definition.default_factory is not MISSING and value == definition.default_factory():
            continue
        details[definition.name] = _schema_value(value)
    return details


def _schema_value(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return schema_details(value)
    if isinstance(value, list):
        return [_schema_value(item) for item in value]
    return value


def relationship_details(relationship: Relationship) -> dict[str, object]:
    details: dict[str, object] = {
        "from": asdict(relationship.from_endpoint),
        "to": asdict(relationship.to_endpoint),
        "cardinality": relationship.cardinality,
        "source": "configured",
    }
    if relationship.name is not None:
        details["name"] = relationship.name
    if relationship.description is not None:
        details["description"] = relationship.description
    return details


def _relationship_matches(
    relationship: Relationship, database_name: str, table_name: str | None, direction: str
) -> bool:
    def matches(endpoint: RelationshipEndpoint) -> bool:
        return endpoint.database.casefold() == database_name.casefold() and (
            table_name is None or endpoint.table.casefold() == table_name.casefold()
        )

    return (direction in {"both", "outgoing"} and matches(relationship.from_endpoint)) or (
        direction in {"both", "incoming"} and matches(relationship.to_endpoint)
    )


def _same_relationship(first: Relationship, second: Relationship) -> bool:
    return (
        first.from_endpoint == second.from_endpoint
        and first.to_endpoint == second.to_endpoint
        and first.cardinality == second.cardinality
    )


def _read_df_text(schema_path: Path) -> str:
    return _decode_df_text(schema_path.read_bytes(), schema_path)


def _decode_df_text(contents: bytes, schema_path: Path) -> str:
    raw_encoding = trailer_codepage(contents)
    if raw_encoding is None:
        source_encoding = "utf-8"
    else:
        try:
            source_encoding = raw_encoding.decode("ascii").strip()
        except UnicodeDecodeError as error:
            raise ValueError(
                f"Schema file has a non-ASCII cpstream declaration {raw_encoding!r}: {schema_path}"
            ) from error
    encoding = _normalize_df_encoding(source_encoding)
    try:
        return contents.decode(encoding)
    except LookupError as error:
        raise ValueError(
            f"Schema file uses an unsupported cpstream '{source_encoding}' (normalized as '{encoding}'): {schema_path}"
        ) from error
    except UnicodeDecodeError as error:
        raise ValueError(
            f"Schema file could not be decoded with cpstream '{source_encoding}' "
            f"(normalized as '{encoding}'): {schema_path}"
        ) from error


def _normalize_df_encoding(encoding: str) -> str:
    normalized = encoding.strip()
    if not normalized:
        return normalized
    try:
        codecs.lookup(normalized)
        return normalized
    except LookupError:
        pass

    compact = re.sub(r"[\s_-]+", "", normalized).casefold()
    if compact == "utf8":
        return "utf-8"
    if match := re.fullmatch(r"iso8859(\d+)", compact):
        return f"iso-8859-{match.group(1)}"
    if match := re.fullmatch(r"(?:windows|cp)(\d+)", compact):
        return f"cp{match.group(1)}"
    return normalized
