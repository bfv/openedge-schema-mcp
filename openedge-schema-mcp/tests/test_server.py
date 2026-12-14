import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.types import Tool

from openedge_schema_mcp import server
from openedge_schema_mcp.schema import parse_df
from openedge_schema_mcp.server import mcp

TOOLS = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
READ_ONLY_TOOLS = [name for name in TOOLS if name != "add_relationship"]
PARAMETERS = [
    (name, parameter) for name, tool in TOOLS.items() for parameter in tool.input_schema.get("properties", {})
]


@pytest.fixture
def examples_project(monkeypatch: pytest.MonkeyPatch, examples_project_file: Path) -> Path:
    """Point the server at the example project, with a fresh shared catalog."""
    monkeypatch.setenv("OPENEDGE_PROJECT_FILE", str(examples_project_file))
    monkeypatch.setattr(server, "_catalogs", {})
    return examples_project_file


# --------------------------------------------------------------------------- server


def test_uses_mcp_v2_server() -> None:
    assert isinstance(mcp, MCPServer)


def test_instructions_only_name_existing_tools() -> None:
    assert mcp.instructions == server.INSTRUCTIONS
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", server.INSTRUCTIONS)) - {"schema_relations"}
    assert named
    assert named <= set(TOOLS)


def test_tool_calls_share_one_catalog_and_parsed_schema(examples_project: Path) -> None:
    with patch("openedge_schema_mcp.schema.parse_df", wraps=parse_df) as parse:
        assert server.catalog() is server.catalog()
        server.list_tables("sports2020")
        server.describe_table("sports2020", "Customer")
        server.find_field("sports2020", "CustNum")

    assert parse.call_count == 1


def test_compare_tools_resolve_paths_from_the_project_file_not_the_working_directory(
    examples_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_file = (examples_project.parent / "sports2020.df").resolve()
    monkeypatch.chdir(tmp_path)

    files = server.compare_schema_files("sports2020.df", "./sports2020.df")
    refs = server.compare_schema_refs("HEAD", "HEAD", "sports2020.df")

    assert files["source"]["base"] == str(schema_file)
    assert files["source"]["target"] == str(schema_file)
    assert refs["source"]["base"] == "HEAD:examples/sports2020.df"
    assert refs["database"] == "sports2020"


def test_compare_schema_files_outside_the_project_needs_the_opt_out(
    examples_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.df"
    outside.write_text((examples_project.parent / "sports2020.df").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT", "")
    with pytest.raises(ValueError, match="OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT"):
        server.compare_schema_files("sports2020.df", str(outside))

    monkeypatch.setenv("OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT", "1")
    result = server.compare_schema_files("sports2020.df", str(outside))

    assert result["source"]["target"] == str(outside.resolve())


# --------------------------------------------------------------------------- tool output


def test_describe_table_leaves_out_defaults_unless_asked(examples_project: Path) -> None:
    compact = server.describe_table("sports2020", "Customer")
    full = server.describe_table("sports2020", "Customer", include_defaults=True)

    cust_num = _by_name(compact["fields"], "CustNum")
    assert cust_num["data_type"] == "integer"
    assert "can_read" not in cust_num
    assert "extent" not in cust_num
    assert "triggers" not in cust_num
    assert "lob_area" not in cust_num
    assert "can_create" not in compact
    full_cust_num = _by_name(full["fields"], "CustNum")
    assert full_cust_num["can_read"] == "*"
    assert full_cust_num["extent"] == 0
    assert full_cust_num["lob_area"] is None
    assert full["can_create"] == "*"
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 2


def test_index_output_keeps_non_default_attributes(examples_project: Path) -> None:
    indexes = {index["name"]: index for index in server.list_indexes("sports2020", "Customer")}

    assert indexes["CustNum"]["primary"]
    assert indexes["CustNum"]["unique"]
    assert "active" not in indexes["CustNum"]
    assert "word" not in indexes["CustNum"]
    assert indexes["Comments"]["components"] == [{"name": "Comments"}]
    assert indexes["Comments"]["word"]


def test_table_context_leaves_out_defaults_unless_asked(examples_project: Path) -> None:
    compact = server.get_table_context("sports2020", "Order", include_related_fields=True)
    full = server.get_table_context("sports2020", "Order", include_related_fields=True, include_defaults=True)

    assert "can_read" not in compact["fields"][0]
    assert "can_read" not in compact["related_tables"][0]["fields"][0]
    assert "active" not in compact["indexes"][0]
    assert full["fields"][0]["can_read"] == "*"
    assert full["related_tables"][0]["fields"][0]["can_read"] == "*"
    assert full["indexes"][0]["active"] is True


LIMITED_CALLS: dict[str, Callable[[int], Any]] = {
    "list_tables": lambda limit: server.list_tables("sports2020", limit=limit),
    "find_field": lambda limit: server.find_field("sports2020", "Num", limit=limit),
    "search_schema": lambda limit: server.search_schema("sports2020", "name", limit=limit),
    "suggest_relationships": lambda limit: server.suggest_relationships("sports2020", limit=limit),
}


@pytest.mark.parametrize("tool", list(LIMITED_CALLS))
def test_list_and_search_tools_are_limited_and_report_truncation(examples_project: Path, tool: str) -> None:
    call = LIMITED_CALLS[tool]

    everything = call(10_000)
    assert not everything["truncated"]
    assert len(everything["items"]) > 2
    limited = call(2)
    assert limited["truncated"]
    assert limited["items"] == everything["items"][:2]
    exact = call(len(everything["items"]))
    assert not exact["truncated"]


def test_list_items_leave_out_unset_values(examples_project: Path) -> None:
    tables: list[dict[str, object]] = list(server.list_tables("sports2020", limit=10_000)["items"])
    fields: list[dict[str, object]] = list(server.find_field("sports2020", "", limit=10_000)["items"])

    assert all(value is not None for item in tables + fields for value in item.values())
    assert any("label" not in item for item in fields)
    assert any("validation_expression" not in item for item in fields)


def test_structured_output_matches_the_returned_value(examples_project: Path) -> None:
    result = asyncio.run(mcp.call_tool("list_tables", {"database": "sports2020", "pattern": "order", "limit": 1}))

    assert not result.is_error
    assert result.structured_content == {
        "items": [{"name": "Order", "description": _description("Order")}],
        "truncated": True,
    }


# --------------------------------------------------------------------------- tool schemas


def test_read_only_tools_include_the_compare_tools() -> None:
    assert {"describe_table", "compare_schema_files", "compare_schema_refs"} <= set(READ_ONLY_TOOLS)


@pytest.mark.parametrize("name", READ_ONLY_TOOLS)
def test_read_only_tools_are_annotated(name: str) -> None:
    annotations = TOOLS[name].annotations

    assert annotations is not None
    assert annotations.read_only_hint is True
    assert annotations.open_world_hint is False


def test_add_relationship_is_annotated_as_non_destructive_write() -> None:
    tool = TOOLS["add_relationship"]

    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True
    assert "relationship catalog file" in (tool.description or "")


def test_compare_schema_versions_is_replaced() -> None:
    assert "compare_schema_versions" not in TOOLS


@pytest.mark.parametrize(
    ("name", "required"),
    [
        ("compare_schema_files", ["base_schema_file", "target_schema_file"]),
        ("compare_schema_refs", ["base_ref", "target_ref", "schema_file"]),
    ],
)
def test_compare_tools_have_required_inputs(name: str, required: list[str]) -> None:
    schema = TOOLS[name].input_schema

    assert schema["required"] == required
    assert schema["properties"]["unique_index_mode"]["enum"] == ["inactive", "active"]


def test_enumerated_parameters_publish_enum_values() -> None:
    direction = TOOLS["find_relationships"].input_schema["properties"]["direction"]
    assert direction["enum"] == ["both", "outgoing", "incoming"]
    cardinality = TOOLS["add_relationship"].input_schema["properties"]["cardinality"]
    assert cardinality["enum"] == ["many-to-one", "one-to-one", "many-to-many"]


@pytest.mark.parametrize(
    ("tool_name", "parameter"),
    [
        ("get_table_context", "relationship_depth"),
        ("get_table_context", "max_related_tables"),
        ("get_related_tables", "depth"),
        ("find_relationship_path", "max_depth"),
        ("list_tables", "limit"),
        ("find_field", "limit"),
        ("search_schema", "limit"),
        ("suggest_relationships", "limit"),
    ],
)
def test_depth_and_limit_parameters_have_bounds_and_descriptions(tool_name: str, parameter: str) -> None:
    schema = TOOLS[tool_name].input_schema["properties"][parameter]

    assert schema["minimum"] == 1
    assert schema["description"]
    if parameter == "limit":
        assert schema["default"] == 100


@pytest.mark.parametrize("tool_name", ["describe_table", "get_table_context"])
def test_detail_tools_offer_include_defaults(tool_name: str) -> None:
    schema = TOOLS[tool_name].input_schema["properties"]["include_defaults"]

    assert schema["type"] == "boolean"
    assert schema["default"] is False


@pytest.mark.parametrize(("name", "parameter"), PARAMETERS)
def test_parameters_have_descriptions(name: str, parameter: str) -> None:
    assert TOOLS[name].input_schema["properties"][parameter].get("description")


@pytest.mark.parametrize(
    ("name", "properties"),
    [
        ("list_tables", ["items", "truncated"]),
        ("get_table_context", ["table", "fields", "indexes", "relationships", "related_tables"]),
        ("add_relationship", ["created", "relationship"]),
        ("compare_schema_files", ["database", "source", "tables", "sequences", "summary"]),
    ],
)
def test_tools_publish_output_schemas(name: str, properties: list[str]) -> None:
    schema = _output_schema(TOOLS[name])

    assert schema["type"] == "object"
    assert list(schema["properties"])[: len(properties)] == properties


def test_list_tools_publish_their_item_shape() -> None:
    schema = _output_schema(TOOLS["find_relationships"])

    items = schema["properties"]["result"]["items"]
    relationship = schema["$defs"][items["$ref"].rsplit("/", 1)[-1]]
    assert relationship["required"] == ["from", "to", "cardinality", "source"]


def _output_schema(tool: Tool) -> dict[str, Any]:
    assert tool.output_schema is not None
    return tool.output_schema


def _by_name(items: Any, name: str) -> dict[str, Any]:
    return next(item for item in items if item["name"] == name)


def _description(table: str) -> str | None:
    return server.catalog().schema("sports2020").table(table).description
