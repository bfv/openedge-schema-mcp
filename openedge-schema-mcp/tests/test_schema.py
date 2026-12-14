import difflib
import json
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from openedge_schema_mcp.schema import (
    Field,
    Relationship,
    RelationshipEndpoint,
    SchemaCatalog,
    _exclusive_file_lock,
    _lock_key,
    Trigger,
    parse_df,
    schema_details,
)


# The write_project fixture (conftest.py).
WriteProject = Callable[[object], Path]


@pytest.fixture
def catalog(examples_project_file: Path) -> SchemaCatalog:
    return SchemaCatalog(examples_project_file)


def _write_relationship_file(directory: Path, database: str, relationships: list[dict[str, object]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{database}.json").write_text(
        json.dumps({"database": database, "relationships": relationships}), encoding="utf-8"
    )


ORDER_CUSTOMER = {
    "from": {"table": "Order", "fields": ["CustNum"]},
    "to": {"table": "Customer", "fields": ["CustNum"]},
    "cardinality": "many-to-one",
}


# --------------------------------------------------------------------------- schema catalog


def test_lists_configured_database_without_connection_string(catalog: SchemaCatalog) -> None:
    databases = catalog.databases()

    assert [database["name"] for database in databases] == ["sports2020"]
    assert "connect" not in databases[0]


def test_parses_customer_fields_and_primary_index(catalog: SchemaCatalog) -> None:
    customer = catalog.schema("sports2020").table("Customer")

    assert next(item.data_type for item in customer.fields if item.name == "CustNum") == "integer"
    assert next(index.fields for index in customer.indexes if index.primary) == ["CustNum"]


def test_finds_tables_fields_and_indexes_case_insensitively(catalog: SchemaCatalog) -> None:
    schema = catalog.schema("sports2020")
    customer = schema.table("CUSTOMER")

    assert schema.find_table("customer") is customer
    assert schema.find_table("NoSuchTable") is None
    found_field = customer.find_field("custnum")
    assert found_field is not None and found_field.name == "CustNum"
    found_index = customer.find_index("CUSTNUM")
    assert found_index is not None and found_index.primary


def test_loads_configured_customer_relationship(catalog: SchemaCatalog) -> None:
    relationships = catalog.relationships("sports2020", "Order")

    assert {
        "from": {"database": "sports2020", "table": "Order", "fields": ["CustNum"]},
        "to": {"database": "sports2020", "table": "Customer", "fields": ["CustNum"]},
        "cardinality": "many-to-one",
        "name": "order_customer",
        "description": "Each order belongs to one customer.",
        "source": "configured",
    } in relationships


def test_relationships_are_hashable_and_compare_by_key() -> None:
    order = RelationshipEndpoint("sports2020", "Order", ("CustNum",))
    customer = RelationshipEndpoint("sports2020", "Customer", ("CustNum",))
    named = Relationship(order, customer, "many-to-one", name="order_customer")
    unnamed = Relationship(order, customer, "many-to-one")

    assert len({named, unnamed, Relationship(order, customer, "many-to-one")}) == 2
    assert named.key == unnamed.key
    assert named.key != Relationship(customer, order, "many-to-one").key


def test_returns_bounded_table_context_from_configured_relationships(catalog: SchemaCatalog) -> None:
    context = catalog.table_context("sports2020", "Order", max_related_tables=1)

    assert context["table"] == {
        "database": "sports2020",
        "name": "Order",
        "description": "The order table contains order header information.",
        "dump_name": "order",
    }
    assert any(item["name"] == "CustNum" for item in context["fields"])
    assert [table["table"] for table in context["related_tables"]] == ["Customer"]
    assert context["relationships"][0]["source"] == "configured"
    assert context["related_tables_truncated"]


def test_rejects_non_positive_related_table_limit(catalog: SchemaCatalog) -> None:
    with pytest.raises(ValueError, match="max_related_tables must be at least 1"):
        catalog.table_context("sports2020", "Order", max_related_tables=0)


def test_suggests_relationship_from_matching_unique_field(catalog: SchemaCatalog) -> None:
    suggestions = catalog.suggested_relationships("sports2020", "Order")

    assert any(suggestion["to"]["table"] == "Customer" for suggestion in suggestions)


def test_loads_and_navigates_cross_database_relationships(
    tmp_path: Path, write_project: WriteProject, sports_schema_file: Path
) -> None:
    project_file = write_project(
        {
            "dbConnections": [
                {"name": "orders", "schemaFile": str(sports_schema_file)},
                {"name": "crm", "schemaFile": str(sports_schema_file)},
            ]
        }
    )
    _write_relationship_file(
        tmp_path / "schema-relations",
        "orders",
        [
            {
                "from": {"table": "Order", "fields": ["CustNum"]},
                "to": {"database": "crm", "table": "Customer", "fields": ["CustNum"]},
                "cardinality": "many-to-one",
            }
        ],
    )
    catalog = SchemaCatalog(project_file)

    incoming = catalog.relationships("crm", "Customer", "incoming")
    path = catalog.relationship_path("orders", "Order", "crm", "Customer")

    assert incoming[0]["from"]["database"] == "orders"
    assert incoming[0]["to"]["database"] == "crm"
    assert path == incoming


def test_uses_configured_relationship_directory(
    tmp_path: Path, write_project: WriteProject, sports_schema_file: Path
) -> None:
    project_file = write_project(
        {
            "schemaRelationsDirectory": "metadata/relations",
            "dbConnections": [{"name": "sports2020", "schemaFile": str(sports_schema_file)}],
        }
    )
    _write_relationship_file(tmp_path / "metadata" / "relations", "sports2020", [ORDER_CUSTOMER])

    relationships = SchemaCatalog(project_file).relationships("sports2020")

    assert len(relationships) == 1


def test_environment_relationship_directory_overrides_project_setting(
    tmp_path: Path, write_project: WriteProject, sports_schema_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_file = write_project(
        {
            "schemaRelationsDirectory": "project-relations",
            "dbConnections": [{"name": "sports2020", "schemaFile": str(sports_schema_file)}],
        }
    )
    override_directory = tmp_path / "override-relations"
    _write_relationship_file(override_directory, "sports2020", [ORDER_CUSTOMER])
    monkeypatch.setenv("OPENEDGE_SCHEMA_RELATIONS_DIR", str(override_directory))

    relationships = SchemaCatalog(project_file).relationships("sports2020")

    assert len(relationships) == 1


def test_adds_relationship_to_catalog_and_avoids_duplicates(tmp_path: Path, sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)

    created = catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])
    duplicate = catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

    document = json.loads((tmp_path / "schema-relations" / "sports2020.json").read_text(encoding="utf-8"))
    assert created["created"]
    assert not duplicate["created"]
    assert len(document["relationships"]) == 1
    assert document["relationships"][0]["from"]["table"] == "OrderLine"


def test_add_relationship_stores_names_as_the_schema_spells_them(tmp_path: Path, sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)

    catalog.add_relationship("sports2020", "order", ["custnum"], "CUSTOMER", ["CUSTNUM"])

    document = json.loads((tmp_path / "schema-relations" / "sports2020.json").read_text(encoding="utf-8"))
    assert document["relationships"] == [
        {
            "from": {"table": "Order", "fields": ["CustNum"]},
            "to": {"table": "Customer", "fields": ["CustNum"]},
            "cardinality": "many-to-one",
        }
    ]


def test_duplicate_relationship_ignores_name_and_description(sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)

    catalog.add_relationship("sports2020", "Order", ["CustNum"], "Customer", ["CustNum"], name="order_customer")
    duplicate = catalog.add_relationship(
        "sports2020", "order", ["custnum"], "CUSTOMER", ["CustNum"], description="Another description"
    )

    assert not duplicate["created"]
    assert duplicate["relationship"]["name"] == "order_customer"
    assert "description" not in duplicate["relationship"]


def test_parsing_one_database_does_not_block_another(write_project: WriteProject, sports_schema_file: Path) -> None:
    project_file = write_project(
        {
            "dbConnections": [
                {"name": "slow", "schemaFile": str(sports_schema_file)},
                {"name": "fast", "schemaFile": str(sports_schema_file)},
            ]
        }
    )
    catalog = SchemaCatalog(project_file)
    slow_parse_started = threading.Event()
    release_slow_parse = threading.Event()

    def parse(database_name: str, schema_file: Path | str) -> object:
        if database_name == "slow":
            slow_parse_started.set()
            assert release_slow_parse.wait(timeout=10)
        return parse_df(database_name, schema_file)

    with patch("openedge_schema_mcp.schema.parse_df", side_effect=parse), ThreadPoolExecutor(max_workers=1) as executor:
        slow = executor.submit(catalog.schema, "slow")
        assert slow_parse_started.wait(timeout=10)
        try:
            # Runs while "slow" is still being parsed; with one shared lock this call would wait for it.
            assert catalog.schema("fast").name == "fast"
        finally:
            release_slow_parse.set()
        assert slow.result(timeout=10).name == "slow"


def test_concurrent_add_relationship_calls_keep_every_relationship(tmp_path: Path, sports_project: Path) -> None:
    relationships = [
        ("OrderLine", ["OrderNum"], "Order", ["OrderNum"]),
        ("Order", ["CustNum"], "Customer", ["CustNum"]),
        ("Order", ["SalesRep"], "SalesRep", ["SalesRep"]),
        ("Invoice", ["CustNum"], "Customer", ["CustNum"]),
        ("Invoice", ["OrderNum"], "Order", ["OrderNum"]),
        ("OrderLine", ["ItemNum"], "Item", ["ItemNum"]),
    ]
    catalog = SchemaCatalog(sports_project)
    barrier = threading.Barrier(len(relationships) * 2)

    def add(relationship: tuple[str, list[str], str, list[str]]) -> bool:
        barrier.wait()
        return catalog.add_relationship("sports2020", *relationship)["created"]

    # Every relationship is submitted twice, so the duplicate check races as well.
    with ThreadPoolExecutor(max_workers=len(relationships) * 2) as executor:
        created = list(executor.map(add, relationships * 2))

    relations_directory = tmp_path / "schema-relations"
    document = json.loads((relations_directory / "sports2020.json").read_text(encoding="utf-8"))
    leftovers = [path.name for path in relations_directory.iterdir() if path.suffix == ".tmp"]
    assert created.count(True) == len(relationships)
    assert sorted(
        (entry["from"]["table"], entry["to"]["table"], entry["from"]["fields"][0])
        for entry in document["relationships"]
    ) == sorted((from_table, to_table, fields[0]) for from_table, fields, to_table, _ in relationships)
    assert leftovers == []


def test_separate_catalogs_on_one_project_keep_every_relationship(tmp_path: Path, sports_project: Path) -> None:
    # Separate catalogs have separate thread locks, like two server processes on the same project.
    relationships = [
        ("OrderLine", ["OrderNum"], "Order", ["OrderNum"]),
        ("Order", ["CustNum"], "Customer", ["CustNum"]),
        ("Order", ["SalesRep"], "Salesrep", ["SalesRep"]),
        ("Invoice", ["CustNum"], "Customer", ["CustNum"]),
        ("Invoice", ["OrderNum"], "Order", ["OrderNum"]),
        ("OrderLine", ["Itemnum"], "Item", ["Itemnum"]),
    ]
    catalogs = [SchemaCatalog(sports_project) for _ in relationships]
    barrier = threading.Barrier(len(relationships))

    def add(index: int) -> bool:
        barrier.wait()
        return catalogs[index].add_relationship("sports2020", *relationships[index])["created"]

    with ThreadPoolExecutor(max_workers=len(relationships)) as executor:
        created = list(executor.map(add, range(len(relationships))))

    document = json.loads((tmp_path / "schema-relations" / "sports2020.json").read_text(encoding="utf-8"))
    assert created == [True] * len(relationships)
    assert len(document["relationships"]) == len(relationships)


def test_relationship_file_lock_times_out_while_another_holder_keeps_it(tmp_path: Path) -> None:
    relations_file = tmp_path / "sports2020.json"
    # The second lock opens its own handle on the lock file, as another process would.
    with (
        _exclusive_file_lock(relations_file),
        pytest.raises(TimeoutError),
        _exclusive_file_lock(relations_file, timeout=0.2),
    ):
        pass
    # Released: the lock can be taken again.
    with _exclusive_file_lock(relations_file, timeout=0.2):
        pass


@pytest.mark.skipif(sys.platform != "win32", reason="extended-length paths exist only on Windows")
def test_lock_key_ignores_the_extended_length_prefix_and_case() -> None:
    assert _lock_key(Path("\\\\?\\C:\\Data\\sports2020.json")) == _lock_key(Path("c:\\data\\SPORTS2020.json"))
    assert _lock_key(Path("\\\\?\\UNC\\server\\share\\db.json")) == _lock_key(Path("\\\\server\\share\\db.json"))


def test_failed_relationship_write_removes_temporary_file(tmp_path: Path, sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)

    with (
        patch("openedge_schema_mcp.schema.json.dump", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

    assert sorted(path.name for path in (tmp_path / "schema-relations").iterdir()) == []


def test_add_relationship_keeps_tab_indentation_and_non_ascii_text(tmp_path: Path, sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)
    relations_directory = tmp_path / "schema-relations"
    relations_directory.mkdir()
    relations_file = relations_directory / "sports2020.json"
    existing = {
        "database": "sports2020",
        "relationships": [{**ORDER_CUSTOMER, "description": "Één bestelling hoort bij één klant."}],
    }
    original = json.dumps(existing, indent="\t", ensure_ascii=False) + "\n"
    relations_file.write_bytes(original.encode("utf-8"))

    catalog.add_relationship(
        "sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"], description="Größe der Bestellung"
    )

    updated = relations_file.read_bytes().decode("utf-8")
    existing["relationships"].append(
        {
            "from": {"table": "OrderLine", "fields": ["OrderNum"]},
            "to": {"table": "Order", "fields": ["OrderNum"]},
            "cardinality": "many-to-one",
            "description": "Größe der Bestellung",
        }
    )
    assert updated == json.dumps(existing, indent="\t", ensure_ascii=False) + "\n"
    diff = list(difflib.unified_diff(original.splitlines(), updated.splitlines(), lineterm="", n=0))[2:]
    removed = [line for line in diff if line.startswith("-")]
    added = [line for line in diff if line.startswith("+")]
    # The diff only adds the new entry (at most the previous closing brace gains a comma).
    assert set(removed) <= {"-\t\t}"}
    assert all(line.startswith("+\t\t") for line in added)
    assert '+\t\t\t"description": "Größe der Bestellung"' in added


def test_add_relationship_keeps_space_indentation_and_crlf_line_endings(tmp_path: Path, sports_project: Path) -> None:
    catalog = SchemaCatalog(sports_project)
    relations_directory = tmp_path / "schema-relations"
    relations_directory.mkdir()
    relations_file = relations_directory / "sports2020.json"
    original = json.dumps({"database": "sports2020", "relationships": []}, indent=4) + "\n"
    relations_file.write_bytes(original.replace("\n", "\r\n").encode("utf-8"))

    catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

    updated = relations_file.read_bytes().decode("utf-8")
    assert '\r\n    "relationships": [\r\n        {\r\n            "from"' in updated
    assert "\n" not in updated.replace("\r\n", "")


@pytest.mark.parametrize(
    ("project", "call", "message"),
    [
        pytest.param(
            {"dbConnections": {"name": "sports2020"}},
            "databases",
            r"dbConnections in .*openedge-project\.json is not a list",
            id="db_connections_not_a_list",
        ),
        pytest.param(
            {"dbConnections": [{"name": "sports2020", "schemaFile": "a.df"}, {"schemaFile": "b.df"}]},
            "schema",
            r'dbConnections\[1\] in .*openedge-project\.json has no "name"',
            id="db_connection_without_name",
        ),
        pytest.param(
            {"dbConnections": [{"name": 42}]},
            "databases",
            r'dbConnections\[0\] in .*openedge-project\.json has a "name" that is not a string',
            id="db_connection_with_non_string_name",
        ),
        pytest.param(
            {"dbConnections": ["sports2020"]},
            "databases",
            r"dbConnections\[0\] in .*openedge-project\.json is not an object",
            id="db_connection_not_an_object",
        ),
    ],
)
def test_rejects_invalid_db_connections(write_project: WriteProject, project: object, call: str, message: str) -> None:
    catalog = SchemaCatalog(write_project(project))

    with pytest.raises(ValueError, match=message):
        if call == "schema":
            catalog.schema("sports2020")
        else:
            catalog.databases()


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(
            'ADD TABLE "Cafe"\n  DESCRIPTION "Café table"\n\n.\nPSC\ncpstream="ISO88591"\n.\n0000000001\n',
            id="normalized",
        ),
        pytest.param(
            'cpstream=UTF-8\n\nADD TABLE "Cafe"\n  DESCRIPTION "Café table"\n\n'
            ".\nPSC  cpstream=ISO88591\n.\n0000000001\n",
            id="last_declaration_wins",
        ),
    ],
)
def test_reads_df_using_the_trailer_cpstream_encoding(
    tmp_path: Path, write_project: WriteProject, contents: str
) -> None:
    (tmp_path / "schema.df").write_bytes(contents.encode("iso-8859-1"))
    project_file = write_project({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]})

    table = SchemaCatalog(project_file).schema("demo").table("Cafe")

    assert table.description == "Café table"


def test_reuses_parsed_schema_until_schema_file_changes(tmp_path: Path, write_project: WriteProject) -> None:
    schema_file = tmp_path / "schema.df"
    schema_file.write_text('ADD TABLE "First"\n\n', encoding="utf-8")
    catalog = SchemaCatalog(write_project({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]}))

    with patch("openedge_schema_mcp.schema.parse_df", wraps=parse_df) as parse:
        first = catalog.schema("demo")
        again = catalog.schema("DEMO")
        assert again is first
        assert parse.call_count == 1

        schema_file.write_text('ADD TABLE "First"\n\nADD TABLE "Second"\n\n', encoding="utf-8")
        changed = catalog.schema("demo")

    assert parse.call_count == 2
    assert [table.name for table in changed.tables.values()] == ["First", "Second"]


# --------------------------------------------------------------------------- schema details


def test_leaves_out_unset_and_default_attributes() -> None:
    name = Field(name="Name", table="Customer", data_type="character", format="x(30)", mandatory=True)

    assert schema_details(name) == {
        "name": "Name",
        "table": "Customer",
        "data_type": "character",
        "format": "x(30)",
        "mandatory": True,
    }


def test_compacts_nested_dataclasses() -> None:
    name = Field(name="Name", table="Customer", data_type="character")
    name.triggers.append(Trigger(event="ASSIGN", procedure="trg/name.p"))

    assert schema_details(name)["triggers"] == [{"event": "ASSIGN", "procedure": "trg/name.p"}]


def test_include_defaults_returns_every_attribute() -> None:
    details = schema_details(Field(name="Name", table="Customer", data_type="character"), include_defaults=True)

    assert details["can_read"] == "*"
    assert details["label"] is None
    assert details["triggers"] == []


# --------------------------------------------------------------------------- relationship lookups
# Relationship files and the project file are read once and read again only when they change.

RELATIONSHIP_SCHEMA = (
    'ADD TABLE "A"\n\nADD FIELD "BId" OF "A" AS integer\n\n'
    'ADD TABLE "B"\n\nADD FIELD "BId" OF "B" AS integer\n\nADD FIELD "CId" OF "B" AS integer\n\n'
    'ADD INDEX "BId" ON "B"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "BId" ASCENDING\n\n'
    'ADD TABLE "C"\n\nADD FIELD "CId" OF "C" AS integer\n\n'
    'ADD INDEX "CId" ON "C"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "CId" ASCENDING\n\n'
)


class RelationshipProject:
    """A project with tables A, B and C, where A.BId references B and B.CId references C."""

    def __init__(self, root: Path, write_project: WriteProject) -> None:
        self.schema_file = root / "schema.df"
        self.schema_file.write_text(RELATIONSHIP_SCHEMA, encoding="utf-8")
        self.project_file = write_project({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]})
        self.relations_directory = root / "schema-relations"
        self.write_relationships([("A", "BId", "B", "BId")])
        self.catalog = SchemaCatalog(self.project_file)

    def write_relationships(self, relationships: list[tuple[str, str, str, str]]) -> None:
        _write_relationship_file(
            self.relations_directory,
            "demo",
            [
                {
                    "from": {"table": source, "fields": [source_field]},
                    "to": {"table": target, "fields": [target_field]},
                    "cardinality": "many-to-one",
                }
                for source, source_field, target, target_field in relationships
            ],
        )


@pytest.fixture
def relationship_project(tmp_path: Path, write_project: WriteProject) -> RelationshipProject:
    return RelationshipProject(tmp_path, write_project)


def test_reads_relationship_and_project_files_once_across_calls(relationship_project: RelationshipProject) -> None:
    catalog = relationship_project.catalog
    with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read_text:
        catalog.relationships("demo", "A")
        catalog.related_tables("demo", "A", 3)
        catalog.relationship_path("demo", "A", "demo", "B")
        catalog.table_context("demo", "B")

    read_files = [call.args[0].name for call in read_text.call_args_list]
    assert read_files.count("demo.json") == 1
    assert read_files.count("openedge-project.json") == 1


def test_reads_relationships_again_when_a_file_changes(relationship_project: RelationshipProject) -> None:
    catalog = relationship_project.catalog
    assert catalog.relationship_path("demo", "A", "demo", "C") == []

    relationship_project.write_relationships([("A", "BId", "B", "BId"), ("B", "CId", "C", "CId")])
    path = catalog.relationship_path("demo", "A", "demo", "C")

    assert [step["to"]["table"] for step in path] == ["B", "C"]


def test_validates_relationships_again_when_the_schema_changes(relationship_project: RelationshipProject) -> None:
    relationship_project.catalog.relationships("demo")

    relationship_project.schema_file.write_text(
        'ADD TABLE "A"\n\nADD TABLE "B"\n\nADD FIELD "BId" OF "B" AS integer\n\n', encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Relationship field was not found in A"):
        relationship_project.catalog.relationships("demo")


def test_reads_project_file_again_when_it_changes(relationship_project: RelationshipProject) -> None:
    catalog = relationship_project.catalog
    assert [database["name"] for database in catalog.databases()] == ["demo"]

    relationship_project.project_file.write_text(
        json.dumps({"dbConnections": [{"name": "renamed", "schemaFile": "schema.df"}]}), encoding="utf-8"
    )

    assert [database["name"] for database in catalog.databases()] == ["renamed"]


def test_finds_shortest_path_in_both_directions(relationship_project: RelationshipProject) -> None:
    relationship_project.write_relationships([("A", "BId", "B", "BId"), ("B", "CId", "C", "CId")])
    catalog = relationship_project.catalog

    forward = catalog.relationship_path("demo", "a", "demo", "c")
    backward = catalog.relationship_path("demo", "C", "demo", "A")

    assert [(step["from"]["table"], step["to"]["table"]) for step in forward] == [("A", "B"), ("B", "C")]
    assert backward == list(reversed(forward))
    assert catalog.relationship_path("demo", "A", "demo", "C", max_depth=1) == []


def test_suggests_single_field_unique_keys_in_table_order(relationship_project: RelationshipProject) -> None:
    suggestions = relationship_project.catalog.suggested_relationships("demo")

    assert [(item["from"]["table"], item["from"]["fields"][0], item["to"]["table"]) for item in suggestions] == [
        ("A", "BId", "B"),
        ("B", "CId", "C"),
    ]
