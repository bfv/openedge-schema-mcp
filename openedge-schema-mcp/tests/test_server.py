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
