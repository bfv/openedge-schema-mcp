import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.mcpserver import MCPServer

from openedge_schema_mcp import server
from openedge_schema_mcp.schema import parse_df
from openedge_schema_mcp.server import mcp


PROJECT_FILE = Path(__file__).parents[2] / "examples" / "openedge-project.json"


class ServerTests(unittest.TestCase):
    def test_uses_mcp_v2_server(self) -> None:
        self.assertIsInstance(mcp, MCPServer)

    def test_tool_calls_share_one_catalog_and_parsed_schema(self) -> None:
        with (
            patch.dict(os.environ, {"OPENEDGE_PROJECT_FILE": str(PROJECT_FILE)}),
            patch.dict(server._catalogs, clear=True),
            patch("openedge_schema_mcp.schema.parse_df", wraps=parse_df) as parse,
        ):
            self.assertIs(server.catalog(), server.catalog())
            server.list_tables("sports2020")
            server.describe_table("sports2020", "Customer")
            server.find_field("sports2020", "CustNum")

        self.assertEqual(1, parse.call_count)

    def test_compare_tools_resolve_paths_from_the_project_file_not_the_working_directory(self) -> None:
        schema_file = (PROJECT_FILE.parent / "sports2020.df").resolve()
        with (
            tempfile.TemporaryDirectory() as elsewhere,
            patch.dict(os.environ, {"OPENEDGE_PROJECT_FILE": str(PROJECT_FILE)}),
            patch.dict(server._catalogs, clear=True),
        ):
            original = Path.cwd()
            os.chdir(elsewhere)
            try:
                files = server.compare_schema_files("sports2020.df", "./sports2020.df")
                refs = server.compare_schema_refs("HEAD", "HEAD", "sports2020.df")
            finally:
                os.chdir(original)

        self.assertEqual(str(schema_file), files["source"]["base"])
        self.assertEqual(str(schema_file), files["source"]["target"])
        self.assertEqual("HEAD:examples/sports2020.df", refs["source"]["base"])
        self.assertEqual("sports2020", refs["database"])

    def test_compare_schema_files_outside_the_project_needs_the_opt_out(self) -> None:
        sports2020 = (PROJECT_FILE.parent / "sports2020.df").read_text(encoding="utf-8")
        environment = {"OPENEDGE_PROJECT_FILE": str(PROJECT_FILE), "OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT": ""}
        with tempfile.TemporaryDirectory() as directory, patch.dict(server._catalogs, clear=True):
            outside = Path(directory) / "outside.df"
            outside.write_text(sports2020, encoding="utf-8")
            with (
                patch.dict(os.environ, environment),
                self.assertRaisesRegex(ValueError, "OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT"),
            ):
                server.compare_schema_files("sports2020.df", str(outside))
            with patch.dict(os.environ, {**environment, "OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT": "1"}):
                result = server.compare_schema_files("sports2020.df", str(outside))

        self.assertEqual(str(outside.resolve()), result["source"]["target"])


class ToolOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"OPENEDGE_PROJECT_FILE": str(PROJECT_FILE)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_describe_table_leaves_out_defaults_unless_asked(self) -> None:
        compact = server.describe_table("sports2020", "Customer")
        full = server.describe_table("sports2020", "Customer", include_defaults=True)

        cust_num = next(field for field in compact["fields"] if field["name"] == "CustNum")
        self.assertEqual("integer", cust_num["data_type"])
        self.assertNotIn("can_read", cust_num)
        self.assertNotIn("extent", cust_num)
        self.assertNotIn("triggers", cust_num)
        self.assertNotIn("lob_area", cust_num)
        self.assertNotIn("can_create", compact)
        full_cust_num = next(field for field in full["fields"] if field["name"] == "CustNum")
        self.assertEqual("*", full_cust_num["can_read"])
        self.assertEqual(0, full_cust_num["extent"])
        self.assertIsNone(full_cust_num["lob_area"])
        self.assertEqual("*", full["can_create"])
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)) / 2)

    def test_index_output_keeps_non_default_attributes(self) -> None:
        indexes = {index["name"]: index for index in server.list_indexes("sports2020", "Customer")}

        self.assertTrue(indexes["CustNum"]["primary"])
        self.assertTrue(indexes["CustNum"]["unique"])
        self.assertNotIn("active", indexes["CustNum"])
        self.assertNotIn("word", indexes["CustNum"])
        self.assertEqual([{"name": "Comments"}], indexes["Comments"]["components"])
        self.assertTrue(indexes["Comments"]["word"])

    def test_table_context_leaves_out_defaults_unless_asked(self) -> None:
        compact = server.get_table_context("sports2020", "Order", include_related_fields=True)
        full = server.get_table_context("sports2020", "Order", include_related_fields=True, include_defaults=True)

        self.assertNotIn("can_read", compact["fields"][0])
        self.assertNotIn("can_read", compact["related_tables"][0]["fields"][0])
        self.assertNotIn("active", compact["indexes"][0])
        self.assertEqual("*", full["fields"][0]["can_read"])
        self.assertEqual("*", full["related_tables"][0]["fields"][0]["can_read"])
        self.assertIs(True, full["indexes"][0]["active"])

    def test_list_and_search_tools_are_limited_and_report_truncation(self) -> None:
        calls = {
            "list_tables": lambda limit: server.list_tables("sports2020", limit=limit),
            "find_field": lambda limit: server.find_field("sports2020", "Num", limit=limit),
            "search_schema": lambda limit: server.search_schema("sports2020", "name", limit=limit),
            "suggest_relationships": lambda limit: server.suggest_relationships("sports2020", limit=limit),
        }
        for name, call in calls.items():
            with self.subTest(tool=name):
                everything = call(10_000)
                self.assertFalse(everything["truncated"])
                self.assertGreater(len(everything["items"]), 2)
                limited = call(2)
                self.assertTrue(limited["truncated"])
                self.assertEqual(everything["items"][:2], limited["items"])
                exact = call(len(everything["items"]))
                self.assertFalse(exact["truncated"])

    def test_list_items_leave_out_unset_values(self) -> None:
        tables = server.list_tables("sports2020", limit=10_000)["items"]
        fields = server.find_field("sports2020", "", limit=10_000)["items"]

        self.assertTrue(all(value is not None for item in tables + fields for value in item.values()))
        self.assertTrue(any("label" not in field for field in fields))
        self.assertTrue(any("validation_expression" not in field for field in fields))


class ToolSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    def test_read_only_tools_are_annotated(self) -> None:
        read_only = [name for name in self.tools if name != "add_relationship"]
        self.assertIn("describe_table", read_only)
        self.assertIn("compare_schema_files", read_only)
        self.assertIn("compare_schema_refs", read_only)
        for name in read_only:
            with self.subTest(tool=name):
                annotations = self.tools[name].annotations
                self.assertIsNotNone(annotations)
                self.assertIs(True, annotations.read_only_hint)
                self.assertIs(False, annotations.open_world_hint)

    def test_add_relationship_is_annotated_as_non_destructive_write(self) -> None:
        tool = self.tools["add_relationship"]
        self.assertIs(False, tool.annotations.read_only_hint)
        self.assertIs(False, tool.annotations.destructive_hint)
        self.assertIs(True, tool.annotations.idempotent_hint)
        self.assertIn("relationship catalog file", tool.description)

    def test_compare_tools_replace_compare_schema_versions_with_required_inputs(self) -> None:
        self.assertNotIn("compare_schema_versions", self.tools)
        expected_required = {
            "compare_schema_files": ["base_schema_file", "target_schema_file"],
            "compare_schema_refs": ["base_ref", "target_ref", "schema_file"],
        }
        for name, required in expected_required.items():
            with self.subTest(tool=name):
                schema = self.tools[name].input_schema
                self.assertEqual(required, schema["required"])
                self.assertEqual(["inactive", "active"], schema["properties"]["unique_index_mode"]["enum"])

    def test_enumerated_parameters_publish_enum_values(self) -> None:
        direction = self.tools["find_relationships"].input_schema["properties"]["direction"]
        self.assertEqual(["both", "outgoing", "incoming"], direction["enum"])
        cardinality = self.tools["add_relationship"].input_schema["properties"]["cardinality"]
        self.assertEqual(["many-to-one", "one-to-one", "many-to-many"], cardinality["enum"])

    def test_depth_and_limit_parameters_have_bounds_and_descriptions(self) -> None:
        bounded = {
            "get_table_context": ["relationship_depth", "max_related_tables"],
            "get_related_tables": ["depth"],
            "find_relationship_path": ["max_depth"],
            "list_tables": ["limit"],
            "find_field": ["limit"],
            "search_schema": ["limit"],
            "suggest_relationships": ["limit"],
        }
        for tool_name, parameters in bounded.items():
            for parameter in parameters:
                with self.subTest(tool=tool_name, parameter=parameter):
                    schema = self.tools[tool_name].input_schema["properties"][parameter]
                    self.assertEqual(1, schema["minimum"])
                    self.assertTrue(schema["description"])
                    if parameter == "limit":
                        self.assertEqual(100, schema["default"])

    def test_detail_tools_offer_include_defaults(self) -> None:
        for tool_name in ("describe_table", "get_table_context"):
            with self.subTest(tool=tool_name):
                schema = self.tools[tool_name].input_schema["properties"]["include_defaults"]
                self.assertEqual("boolean", schema["type"])
                self.assertIs(False, schema["default"])

    def test_parameters_have_descriptions(self) -> None:
        for name, tool in self.tools.items():
            for parameter, schema in tool.input_schema.get("properties", {}).items():
                with self.subTest(tool=name, parameter=parameter):
                    self.assertTrue(schema.get("description"))
