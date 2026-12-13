# OpenEdge Schema MCP

An stdio MCP server that reads the `dbConnections` entries in an OpenEdge `openedge-project.json`, parses their `schemaFile` `.df` exports, and maintains a relationship catalog. It never connects to a database and never exposes a database connection string.

## Tools

- `list_databases`
- `list_tables`
- `describe_table`
- `get_table_context` (one table's fields and indexes, plus bounded configured relationship context)
- `find_field`
- `list_indexes`
- `list_sequences`
- `find_relationships` (from `schema-relations/<database>.json`)
- `get_related_tables`
- `find_relationship_path`
- `suggest_relationships` (candidates to review before configuring)
- `add_relationship` (validates and adds a relationship to the JSON catalog)
- `search_schema`
- `compare_schema_files` (compares two `.df` files)
- `compare_schema_refs` (compares one `.df` file across two Git refs)

### Response size

Responses are kept small, because MCP clients pass them to a language model:

- `describe_table`, `get_table_context` and `list_indexes` leave out attributes that are unset
  (`null`) or equal to their default, such as `can_read: "*"`, `mandatory: false`, `extent: 0`,
  `active: true` or an empty `triggers` list. Pass `include_defaults=true` to `describe_table` or
  `get_table_context` for every attribute.
- `list_tables`, `find_field`, `search_schema` and `suggest_relationships` take a `limit`
  (default 100) and return `{"items": [...], "truncated": bool}`; `truncated` is `true` when more
  results matched. `list_tables` and `find_field` items leave out unset values.
- The compare result only lists the change kinds that occur: empty `added`, `removed`, `renamed`
  and `modified` lists are left out, as are the `*_classification` and `*_reason` texts of change
  kinds that do not occur, `primary_changed` when it is false and `warnings` when there are none.
  An unchanged section is `{}`; `summary` always has all three counts.

```text
compare_schema_files(
    base_schema_file="db/schema/before.df",
    target_schema_file="db/schema/current.df",
)
compare_schema_refs(
    base_ref="main",
    target_ref="feature/customer-credit-limit",
    schema_file="db/schema/current.df",
)
```

Both tools are read-only. Relative paths are resolved against the directory of the project file,
not the server's working directory. `compare_schema_files` only reads files inside that directory
(after resolving symbolic links and `..`); set `OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT=1` in the
server environment to compare exports stored elsewhere. For `compare_schema_refs`, `schema_file`
must be a relative `.df` path inside the project directory, and the Git repository is the one that
contains the project file.
Git comparisons read schema blobs directly from Git and do not change the working tree.
The response groups table, field, index, and sequence changes and summarizes their
additive, potential data-migration, and breaking classifications. Change kinds that do not occur
are left out (see [Response size](#response-size)).

Parsing follows the Data Dictionary loader (`prodict/dump/_lodsddl.p`) and the delta
(`include_delta_df=True`) follows the incremental dump (`prodict/dump/_dmpincr.p`) of the
[OpenEdge ADE sources](https://github.com/consultingwerk/ADE-Sourcecode/tree/OpenEdge_12_8_LTS).
Optional parameters:

- `renames`: rename-file entries `T,old,new`, `F,table,old,new` or `S,old,new`, so renamed
  objects are renamed instead of dropped and added.
- `unique_index_mode`: `"inactive"` (default, as `DUMP_INC_INDEXMODE`) or `"active"` for new
  unique indexes on existing tables.

Fields whose data type (other than `integer` to `int64`) or extent changed are dropped and added
again; such changes are classified as breaking. Area and multi-tenancy differences are reported
in `warnings` and are not part of the delta.

## Relationships

By default, add reviewed relationships to `schema-relations/<database>.json`, next to the project file. Set `schemaRelationsDirectory` in `openedge-project.json` to configure a different directory; relative paths are resolved from the project file. `OPENEDGE_SCHEMA_RELATIONS_DIR` takes precedence, so an MCP client can supply a workstation-specific directory. An endpoint inherits the document-level `database` unless it supplies its own `database`, which supports cross-database relationships.

```json
{
	"database": "sports2020",
	"relationships": [
		{
			"from": { "table": "Order", "fields": ["CustNum"] },
			"to": { "database": "crm", "table": "Customer", "fields": ["CustNum"] },
			"cardinality": "many-to-one",
			"name": "order_customer"
		}
	]
}
```

Each referenced database, table, and field is validated while loading. `suggest_relationships` only proposes local candidates whose field name and type match a single-field unique target index; it never changes this configuration.

## Table context

`get_table_context` combines the complete schema metadata for a start table with configured relationships and compact metadata for connected tables. It only uses relationships in the reviewed catalog; it does not infer relationships.

```text
get_table_context(
	database="sports2020",
	table="OrderLine",
	relationship_depth=1,
	include_related_fields=false,
	max_related_tables=20,
)
```

The response contains `table`, `fields`, `indexes`, `relationships`, and `related_tables`. Related-table metadata includes its name, description, depth, relationship fields, and primary or unique index fields. Set `include_related_fields` to include full field definitions for related tables. `max_related_tables` bounds the response, and `related_tables_truncated` reports when the limit was reached. Field and index attributes that are unset or at their default are left out; set `include_defaults` to return all of them.

## Development container

Install Docker Desktop and the VS Code **Dev Containers** extension. In VS Code, run **Dev Containers: Reopen in Container**. Python and `uv` then run only inside the container; they do not need to be installed on the host.

After the container has opened, run the tests from the integrated terminal:

```sh
cd openedge-schema-mcp
uv run pytest
```

Lint, format check and type check, as in CI:

```sh
uv run ruff check
uv run ruff format --check
uv run mypy
```

## Run locally

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run:

```sh
uv run --directory /path/to/openedge-schema-mcp openedge-schema-mcp
```

Set `OPENEDGE_PROJECT_FILE` to the path of the project's `openedge-project.json`. Without it, the server reads
`openedge-project.json` from its working directory, which `uv run --directory` sets to the tool directory,
so MCP client configurations (such as [mcp.json.example](mcp.json.example)) should always set it.

## Configure VS Code

Merge [mcp.json.example](mcp.json.example) into the local `.vscode/mcp.json`. That file is intentionally ignored because it can contain workstation-specific MCP credentials.

Run the tests with:

```sh
uv run --directory /path/to/openedge-schema-mcp pytest
```