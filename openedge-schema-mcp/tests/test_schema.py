from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import difflib
import json
import tempfile
import threading
import unittest
from unittest.mock import patch

from openedge_schema_mcp.schema import Field, SchemaCatalog, Trigger, parse_df, schema_details


REPOSITORY_ROOT = Path(__file__).parents[2]
PROJECT_FILE = REPOSITORY_ROOT / "examples" / "openedge-project.json"


class SchemaCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = SchemaCatalog(PROJECT_FILE)

    def test_lists_configured_database_without_connection_string(self) -> None:
        databases = self.catalog.databases()

        self.assertEqual(["sports2020"], [database["name"] for database in databases])
        self.assertNotIn("connect", databases[0])

    def test_parses_customer_fields_and_primary_index(self) -> None:
        customer = self.catalog.schema("sports2020").table("Customer")

        self.assertEqual("integer", next(field.data_type for field in customer.fields if field.name == "CustNum"))
        self.assertEqual(["CustNum"], next(index.fields for index in customer.indexes if index.primary))

    def test_loads_configured_customer_relationship(self) -> None:
        relationships = self.catalog.relationships("sports2020", "Order")

        self.assertIn(
            {
                "from": {"database": "sports2020", "table": "Order", "fields": ["CustNum"]},
                "to": {"database": "sports2020", "table": "Customer", "fields": ["CustNum"]},
                "cardinality": "many-to-one",
                "name": "order_customer",
                "description": "Each order belongs to one customer.",
                "source": "configured",
            },
            relationships,
        )

    def test_returns_bounded_table_context_from_configured_relationships(self) -> None:
        context = self.catalog.table_context("sports2020", "Order", max_related_tables=1)

        self.assertEqual(
            {
                "database": "sports2020",
                "name": "Order",
                "description": "The order table contains order header information.",
                "dump_name": "order",
            },
            context["table"],
        )
        self.assertTrue(any(field["name"] == "CustNum" for field in context["fields"]))
        self.assertEqual(["Customer"], [table["table"] for table in context["related_tables"]])
        self.assertEqual("configured", context["relationships"][0]["source"])
        self.assertTrue(context["related_tables_truncated"])

    def test_rejects_non_positive_related_table_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "max_related_tables must be at least 1"):
            self.catalog.table_context("sports2020", "Order", max_related_tables=0)

    def test_suggests_relationship_from_matching_unique_field(self) -> None:
        suggestions = self.catalog.suggested_relationships("sports2020", "Order")

        self.assertTrue(any(suggestion["to"]["table"] == "Customer" for suggestion in suggestions))

    def test_loads_and_navigates_cross_database_relationships(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps(
                    {
                        "dbConnections": [
                            {"name": "orders", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")},
                            {"name": "crm", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            relations_directory = project_directory / "schema-relations"
            relations_directory.mkdir()
            (relations_directory / "orders.json").write_text(
                json.dumps(
                    {
                        "database": "orders",
                        "relationships": [
                            {
                                "from": {"table": "Order", "fields": ["CustNum"]},
                                "to": {"database": "crm", "table": "Customer", "fields": ["CustNum"]},
                                "cardinality": "many-to-one",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            catalog = SchemaCatalog(project_file)

            incoming = catalog.relationships("crm", "Customer", "incoming")
            path = catalog.relationship_path("orders", "Order", "crm", "Customer")

        self.assertEqual("orders", incoming[0]["from"]["database"])
        self.assertEqual("crm", incoming[0]["to"]["database"])
        self.assertEqual(incoming, path)

    def test_uses_configured_relationship_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps(
                    {
                        "schemaRelationsDirectory": "metadata/relations",
                        "dbConnections": [
                            {"name": "sports2020", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            relations_directory = project_directory / "metadata" / "relations"
            relations_directory.mkdir(parents=True)
            (relations_directory / "sports2020.json").write_text(
                json.dumps(
                    {
                        "database": "sports2020",
                        "relationships": [
                            {
                                "from": {"table": "Order", "fields": ["CustNum"]},
                                "to": {"table": "Customer", "fields": ["CustNum"]},
                                "cardinality": "many-to-one",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            relationships = SchemaCatalog(project_file).relationships("sports2020")

        self.assertEqual(1, len(relationships))

    def test_environment_relationship_directory_overrides_project_setting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps(
                    {
                        "schemaRelationsDirectory": "project-relations",
                        "dbConnections": [
                            {"name": "sports2020", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            override_directory = project_directory / "override-relations"
            override_directory.mkdir()
            (override_directory / "sports2020.json").write_text(
                json.dumps(
                    {
                        "database": "sports2020",
                        "relationships": [
                            {
                                "from": {"table": "Order", "fields": ["CustNum"]},
                                "to": {"table": "Customer", "fields": ["CustNum"]},
                                "cardinality": "many-to-one",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with patch.dict("os.environ", {"OPENEDGE_SCHEMA_RELATIONS_DIR": str(override_directory)}):
                relationships = SchemaCatalog(project_file).relationships("sports2020")

        self.assertEqual(1, len(relationships))

    def test_adds_relationship_to_catalog_and_avoids_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps(
                    {
                        "dbConnections": [
                            {"name": "sports2020", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            catalog = SchemaCatalog(project_file)

            created = catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])
            duplicate = catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

            relations_file = project_directory / "schema-relations" / "sports2020.json"
            document = json.loads(relations_file.read_text(encoding="utf-8"))

        self.assertTrue(created["created"])
        self.assertFalse(duplicate["created"])
        self.assertEqual(1, len(document["relationships"]))
        self.assertEqual("OrderLine", document["relationships"][0]["from"]["table"])

    def _write_project(self, project_directory: Path, project: object) -> Path:
        project_file = project_directory / "openedge-project.json"
        project_file.write_text(json.dumps(project), encoding="utf-8")
        return project_file

    def _sports_project(self, project_directory: Path) -> Path:
        return self._write_project(
            project_directory,
            {"dbConnections": [{"name": "sports2020", "schemaFile": str(PROJECT_FILE.parent / "sports2020.df")}]},
        )

    def test_concurrent_add_relationship_calls_keep_every_relationship(self) -> None:
        relationships = [
            ("OrderLine", ["OrderNum"], "Order", ["OrderNum"]),
            ("Order", ["CustNum"], "Customer", ["CustNum"]),
            ("Order", ["SalesRep"], "Salesrep", ["SalesRep"]),
            ("Invoice", ["CustNum"], "Customer", ["CustNum"]),
            ("Invoice", ["OrderNum"], "Order", ["OrderNum"]),
            ("OrderLine", ["Itemnum"], "Item", ["Itemnum"]),
        ]
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            catalog = SchemaCatalog(self._sports_project(project_directory))
            barrier = threading.Barrier(len(relationships) * 2)

            def add(relationship: tuple[str, list[str], str, list[str]]) -> bool:
                barrier.wait()
                return catalog.add_relationship("sports2020", *relationship)["created"]

            # Every relationship is submitted twice, so the duplicate check races as well.
            with ThreadPoolExecutor(max_workers=len(relationships) * 2) as executor:
                created = list(executor.map(add, relationships * 2))

            relations_directory = project_directory / "schema-relations"
            document = json.loads((relations_directory / "sports2020.json").read_text(encoding="utf-8"))
            leftovers = [path.name for path in relations_directory.iterdir() if path.suffix == ".tmp"]

        self.assertEqual(len(relationships), created.count(True))
        self.assertEqual(
            sorted((from_table, to_table, fields[0]) for from_table, fields, to_table, _ in relationships),
            sorted(
                (entry["from"]["table"], entry["to"]["table"], entry["from"]["fields"][0])
                for entry in document["relationships"]
            ),
        )
        self.assertEqual([], leftovers)

    def test_failed_relationship_write_removes_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            catalog = SchemaCatalog(self._sports_project(project_directory))

            with (
                patch("openedge_schema_mcp.schema.json.dump", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

            relations_directory = project_directory / "schema-relations"
            remaining = sorted(path.name for path in relations_directory.iterdir())

        self.assertEqual([], remaining)

    def test_add_relationship_keeps_tab_indentation_and_non_ascii_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            catalog = SchemaCatalog(self._sports_project(project_directory))
            relations_directory = project_directory / "schema-relations"
            relations_directory.mkdir()
            relations_file = relations_directory / "sports2020.json"
            existing = {
                "database": "sports2020",
                "relationships": [
                    {
                        "from": {"table": "Order", "fields": ["CustNum"]},
                        "to": {"table": "Customer", "fields": ["CustNum"]},
                        "cardinality": "many-to-one",
                        "description": "Één bestelling hoort bij één klant.",
                    }
                ],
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
        self.assertEqual(json.dumps(existing, indent="\t", ensure_ascii=False) + "\n", updated)
        diff = list(difflib.unified_diff(original.splitlines(), updated.splitlines(), lineterm="", n=0))[2:]
        removed = [line for line in diff if line.startswith("-")]
        added = [line for line in diff if line.startswith("+")]
        # The diff only adds the new entry (at most the previous closing brace gains a comma).
        self.assertLessEqual(set(removed), {"-\t\t}"})
        self.assertTrue(all(line.startswith("+\t\t") for line in added))
        self.assertIn('+\t\t\t"description": "Größe der Bestellung"', added)

    def test_add_relationship_keeps_space_indentation_and_crlf_line_endings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            catalog = SchemaCatalog(self._sports_project(project_directory))
            relations_directory = project_directory / "schema-relations"
            relations_directory.mkdir()
            relations_file = relations_directory / "sports2020.json"
            original = json.dumps({"database": "sports2020", "relationships": []}, indent=4) + "\n"
            relations_file.write_bytes(original.replace("\n", "\r\n").encode("utf-8"))

            catalog.add_relationship("sports2020", "OrderLine", ["OrderNum"], "Order", ["OrderNum"])

            updated = relations_file.read_bytes().decode("utf-8")

        self.assertIn('\r\n    "relationships": [\r\n        {\r\n            "from"', updated)
        self.assertNotIn("\n", updated.replace("\r\n", ""))

    def test_rejects_db_connections_that_are_not_a_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = SchemaCatalog(self._write_project(Path(directory), {"dbConnections": {"name": "sports2020"}}))

            with self.assertRaisesRegex(ValueError, r"dbConnections in .*openedge-project\.json is not a list"):
                catalog.databases()

    def test_rejects_db_connection_without_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = {"dbConnections": [{"name": "sports2020", "schemaFile": "a.df"}, {"schemaFile": "b.df"}]}
            catalog = SchemaCatalog(self._write_project(Path(directory), project))

            with self.assertRaisesRegex(ValueError, r'dbConnections\[1\] in .*openedge-project\.json has no "name"'):
                catalog.schema("sports2020")

    def test_rejects_db_connection_with_non_string_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = SchemaCatalog(self._write_project(Path(directory), {"dbConnections": [{"name": 42}]}))

            with self.assertRaisesRegex(
                ValueError, r'dbConnections\[0\] in .*openedge-project\.json has a "name" that is not a string'
            ):
                catalog.databases()

    def test_rejects_db_connection_that_is_not_an_object(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = SchemaCatalog(self._write_project(Path(directory), {"dbConnections": ["sports2020"]}))

            with self.assertRaisesRegex(ValueError, r"dbConnections\[0\] in .*openedge-project\.json is not an object"):
                catalog.databases()

    def test_reads_df_using_normalized_cpstream_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            schema_file = project_directory / "schema.df"
            schema_file.write_bytes(
                ('ADD TABLE "Cafe"\n  DESCRIPTION "Café table"\n\n.\nPSC\ncpstream="ISO88591"\n.\n0000000001\n').encode(
                    "iso-8859-1"
                )
            )
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]}),
                encoding="utf-8",
            )

            table = SchemaCatalog(project_file).schema("demo").table("Cafe")

        self.assertEqual("Café table", table.description)

    def test_prefers_last_cpstream_declaration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            schema_file = project_directory / "schema.df"
            schema_file.write_bytes(
                (
                    "cpstream=UTF-8\n"
                    "\n"
                    'ADD TABLE "Cafe"\n'
                    '  DESCRIPTION "Café table"\n'
                    "\n"
                    ".\n"
                    "PSC  cpstream=ISO88591\n"
                    ".\n"
                    "0000000001\n"
                ).encode("iso-8859-1")
            )
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]}),
                encoding="utf-8",
            )

            table = SchemaCatalog(project_file).schema("demo").table("Cafe")

        self.assertEqual("Café table", table.description)

    def test_reuses_parsed_schema_until_schema_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_directory = Path(directory)
            schema_file = project_directory / "schema.df"
            schema_file.write_text('ADD TABLE "First"\n\n', encoding="utf-8")
            project_file = project_directory / "openedge-project.json"
            project_file.write_text(
                json.dumps({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]}),
                encoding="utf-8",
            )
            catalog = SchemaCatalog(project_file)

            with patch("openedge_schema_mcp.schema.parse_df", wraps=parse_df) as parse:
                first = catalog.schema("demo")
                again = catalog.schema("DEMO")
                self.assertIs(first, again)
                self.assertEqual(1, parse.call_count)

                schema_file.write_text('ADD TABLE "First"\n\nADD TABLE "Second"\n\n', encoding="utf-8")
                changed = catalog.schema("demo")

            self.assertEqual(2, parse.call_count)
            self.assertEqual(["First", "Second"], [table.name for table in changed.tables.values()])


class SchemaDetailsTests(unittest.TestCase):
    def test_leaves_out_unset_and_default_attributes(self) -> None:
        field = Field(name="Name", table="Customer", data_type="character", format="x(30)", mandatory=True)

        self.assertEqual(
            {"name": "Name", "table": "Customer", "data_type": "character", "format": "x(30)", "mandatory": True},
            schema_details(field),
        )

    def test_compacts_nested_dataclasses(self) -> None:
        field = Field(name="Name", table="Customer", data_type="character")
        field.triggers.append(Trigger(event="ASSIGN", procedure="trg/name.p"))

        self.assertEqual([{"event": "ASSIGN", "procedure": "trg/name.p"}], schema_details(field)["triggers"])

    def test_include_defaults_returns_every_attribute(self) -> None:
        field = Field(name="Name", table="Customer", data_type="character")

        details = schema_details(field, include_defaults=True)

        self.assertEqual("*", details["can_read"])
        self.assertIsNone(details["label"])
        self.assertEqual([], details["triggers"])


class RelationshipLookupTests(unittest.TestCase):
    """Relationship files and the project file are read once and read again only when they change."""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.schema_file = self.root / "schema.df"
        self.schema_file.write_text(
            'ADD TABLE "A"\n\nADD FIELD "BId" OF "A" AS integer\n\n'
            'ADD TABLE "B"\n\nADD FIELD "BId" OF "B" AS integer\n\nADD FIELD "CId" OF "B" AS integer\n\n'
            'ADD INDEX "BId" ON "B"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "BId" ASCENDING\n\n'
            'ADD TABLE "C"\n\nADD FIELD "CId" OF "C" AS integer\n\n'
            'ADD INDEX "CId" ON "C"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "CId" ASCENDING\n\n',
            encoding="utf-8",
        )
        self.project_file = self.root / "openedge-project.json"
        self.project_file.write_text(
            json.dumps({"dbConnections": [{"name": "demo", "schemaFile": "schema.df"}]}), encoding="utf-8"
        )
        self.relations_file = self.root / "schema-relations" / "demo.json"
        self.relations_file.parent.mkdir()
        self.write_relationships([("A", "BId", "B", "BId")])
        self.catalog = SchemaCatalog(self.project_file)

    def write_relationships(self, relationships: list[tuple[str, str, str, str]]) -> None:
        self.relations_file.write_text(
            json.dumps(
                {
                    "database": "demo",
                    "relationships": [
                        {
                            "from": {"table": source, "fields": [source_field]},
                            "to": {"table": target, "fields": [target_field]},
                            "cardinality": "many-to-one",
                        }
                        for source, source_field, target, target_field in relationships
                    ],
                }
            ),
            encoding="utf-8",
        )

    def test_reads_relationship_and_project_files_once_across_calls(self) -> None:
        with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read_text:
            self.catalog.relationships("demo", "A")
            self.catalog.related_tables("demo", "A", 3)
            self.catalog.relationship_path("demo", "A", "demo", "B")
            self.catalog.table_context("demo", "B")

        read_files = [call.args[0].name for call in read_text.call_args_list]
        self.assertEqual(1, read_files.count("demo.json"))
        self.assertEqual(1, read_files.count("openedge-project.json"))

    def test_reads_relationships_again_when_a_file_changes(self) -> None:
        self.assertEqual([], self.catalog.relationship_path("demo", "A", "demo", "C"))

        self.write_relationships([("A", "BId", "B", "BId"), ("B", "CId", "C", "CId")])
        path = self.catalog.relationship_path("demo", "A", "demo", "C")

        self.assertEqual(["B", "C"], [step["to"]["table"] for step in path])

    def test_validates_relationships_again_when_the_schema_changes(self) -> None:
        self.catalog.relationships("demo")

        self.schema_file.write_text(
            'ADD TABLE "A"\n\nADD TABLE "B"\n\nADD FIELD "BId" OF "B" AS integer\n\n', encoding="utf-8"
        )

        with self.assertRaisesRegex(ValueError, "Relationship field was not found in A"):
            self.catalog.relationships("demo")

    def test_reads_project_file_again_when_it_changes(self) -> None:
        self.assertEqual(["demo"], [database["name"] for database in self.catalog.databases()])

        self.project_file.write_text(
            json.dumps({"dbConnections": [{"name": "renamed", "schemaFile": "schema.df"}]}), encoding="utf-8"
        )

        self.assertEqual(["renamed"], [database["name"] for database in self.catalog.databases()])

    def test_finds_shortest_path_in_both_directions(self) -> None:
        self.write_relationships([("A", "BId", "B", "BId"), ("B", "CId", "C", "CId")])

        forward = self.catalog.relationship_path("demo", "a", "demo", "c")
        backward = self.catalog.relationship_path("demo", "C", "demo", "A")

        self.assertEqual([("A", "B"), ("B", "C")], [(step["from"]["table"], step["to"]["table"]) for step in forward])
        self.assertEqual(list(reversed(forward)), backward)
        self.assertEqual([], self.catalog.relationship_path("demo", "A", "demo", "C", max_depth=1))

    def test_suggests_single_field_unique_keys_in_table_order(self) -> None:
        suggestions = self.catalog.suggested_relationships("demo")

        self.assertEqual(
            [("A", "BId", "B"), ("B", "CId", "C")],
            [(item["from"]["table"], item["from"]["fields"][0], item["to"]["table"]) for item in suggestions],
        )
