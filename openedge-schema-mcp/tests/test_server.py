import asyncio
import os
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


class ToolSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    def test_read_only_tools_are_annotated(self) -> None:
        # The schema comparison tools are annotated in their own change.
        read_only = [name for name in self.tools if name != "add_relationship" and not name.startswith("compare_")]
        self.assertIn("describe_table", read_only)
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
        }
        for tool_name, parameters in bounded.items():
            for parameter in parameters:
                with self.subTest(tool=tool_name, parameter=parameter):
                    schema = self.tools[tool_name].input_schema["properties"][parameter]
                    self.assertEqual(1, schema["minimum"])
                    self.assertTrue(schema["description"])

    def test_parameters_have_descriptions(self) -> None:
        for name, tool in self.tools.items():
            if name.startswith("compare_"):
                continue
            for parameter, schema in tool.input_schema.get("properties", {}).items():
                with self.subTest(tool=name, parameter=parameter):
                    self.assertTrue(schema.get("description"))
