# OpenEdge Schema MCP

An MCP server that lets AI assistants explore OpenEdge database schemas and maintain a relationship catalog. It reads `.df` exports referenced by `openedge-project.json`; it never connects to a database or returns connection strings.

## 0. How a project uses it

The server is a separate Python process. It is not added to the OpenEdge `PROPATH`, and it does not connect to the database. VS Code starts the server and passes it the path to the OpenEdge project file. The server then reads the schema exports and relationship catalog from that project.

The recommended setup runs a version-pinned release directly from GitHub. A local checkout is only needed when developing or testing a server change.

```text
my-openedge-project/
├── .vscode/
│   └── mcp.json                         # Starts the MCP server
├── openedge-project.json                # Existing OpenEdge project configuration
├── sports2020.df                        # Schema export referenced by schemaFile
├── schema-relations/
│   └── sports2020.json                  # Relationship catalog
```

## 1. Configure schema file locations

The Riverside OpenEdge ABL extension is assumed here.<br/>
Export a `.df` file for each database and set its location in the database's `schemaFile` property. There is no global schema-directory setting: every database can have its own schema file location.<br/>
```json
// openedge-project.json
{
  "dbConnections": [
    {
      "name": "sports2020",
      "connect": "-db sports2020 -S 10000 -H db",
      "schemaFile": "./schema/sports2020.df",
      "aliases": []
    }
  ]
}
```

`schemaFile` is resolved relative to `openedge-project.json`. It may also be an absolute path when the exports are stored outside the project directory. The connection string is only needed by your OpenEdge project; the MCP server neither uses nor returns it.

`OPENEDGE_PROJECT_FILE` in `.vscode/mcp.json` selects the `openedge-project.json` file the MCP server reads. The `schemaFile` values inside that selected project file determine the schema locations.

## 2. Configure relationships

OpenEdge schemas do not contain formal foreign keys. By default, store reviewed relationships in `schema-relations/<database>.json`:

```json
{
  "database": "sports2020",
  "relationships": [
    {
      "from": { "table": "Order", "fields": ["CustNum"] },
      "to": { "table": "Customer", "fields": ["CustNum"] },
      "cardinality": "many-to-one",
      "name": "order_customer"
    }
  ]
}
```

`from` is the referencing table and `to` is the target or parent table. Both endpoints inherit the document-level database, but may specify their own `database` for cross-database relationships:

```json
{
  "database": "orders",
  "relationships": [
    {
      "from": { "table": "Order", "fields": ["CustNum"] },
      "to": {
        "database": "crm",
        "table": "Customer",
        "fields": ["CustNum"]
      },
      "cardinality": "many-to-one"
    }
  ]
}
```

The server validates every referenced database, table, and field while loading. Use `suggest_relationships` to find local candidates, then review them before adding them to the catalog. `add_relationship` lets an MCP client create a relationship from a prompt; it validates the endpoints and does not add an identical relationship twice.

Set `schemaRelationsDirectory` in `openedge-project.json` to use another directory. Relative paths are resolved from the project file:

```json
{
  "schemaRelationsDirectory": "./metadata/schema-relations",
  "dbConnections": []
}
```

`OPENEDGE_SCHEMA_RELATIONS_DIR` overrides this setting, which is useful when each workstation needs a different relationship catalog.

## 3. Compare schema versions

Two read-only tools compare schema exports. They parse `.df` files only; they do not connect to a database or change the working tree.

Compare two files with `compare_schema_files`:

```text
compare_schema_files(
  base_schema_file="schema/before.df",
  target_schema_file="schema/current.df",
)
```

Compare one schema file across two Git references with `compare_schema_refs`:

```text
compare_schema_refs(
  base_ref="main",
  target_ref="feature/customer-credit-limit",
  schema_file="schema/current.df",
)
```

Paths are resolved against the directory of `openedge-project.json` (see `OPENEDGE_PROJECT_FILE`), not the working directory of the server process. A relative `base_schema_file` or `target_schema_file` is relative to that directory. Both files must be inside the project directory or one of its subdirectories, checked after symbolic links and `..` are resolved. To compare exports stored elsewhere, set `OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT=1` in the server's `env` in `.vscode/mcp.json`; the setting belongs to the user's configuration, so the model cannot turn it on. `schema_file` must be a relative `.df` path inside the project directory, and the Git repository is the one that contains the project file. Optionally set `database` to name the compared schema in the response. The result groups table, field, index, and sequence changes (added, removed, renamed, modified), summarizes `additive_changes`, `potential_data_migrations`, and `breaking_changes`, and lists `warnings` such as area changes or unique indexes that are created inactive. Only the change kinds that occur are listed: empty lists, the classification texts of change kinds that do not occur, and an empty `warnings` list are left out.

Set `include_delta_df=true` to also return a UTF-8 Data Administration delta file in `delta_df`. It contains the required PSC trailer and byte count and uses the line endings of the target `.df`; it is returned as text and is not written to disk. Save it as UTF-8 without a byte order mark and keep its line endings: the trailer declares `cpstream=UTF-8` and the byte count is computed for that encoding, so a file saved in another code page (such as 1252) loads with the wrong characters or a wrong byte count.

```text
compare_schema_files(
  base_schema_file="schema/before.df",
  target_schema_file="schema/current.df",
  include_delta_df=true,
  renames=["T,Client,Customer", "F,Customer,Naam,Name"],
)
```

The `.df` parsing and the delta follow the OpenEdge Data Dictionary sources (`prodict/dump/_lodsddl.p`, `_dmpdefs.p` and `_dmpincr.p` in the [ADE sources](https://github.com/consultingwerk/ADE-Sourcecode/tree/OpenEdge_12_8_LTS)), so the delta is built the way *Create Incremental .df File* builds it:

- Objects are matched by name, ignoring case. Without a rename entry, a table, field, or sequence that is missing in the target is dropped. Pass `renames` in the format of the incremental dump rename file (`DUMP_INC_RENAMEFILE`): `T,old,new`, `F,table,old,new` (with the table name of the target), or `S,old,new`. A renamed object keeps its data.
- A field whose data type or extent changed is dropped and added again, so its stored values are lost. Only `integer` to `int64` is changed in place. When an index uses the field, the field is first renamed to `Z_<name>01` and dropped after the indexes are rebuilt.
- Indexes are matched by their components (fields, data types, order, unique and word flags), so an index with the same components but another name is renamed. A changed index is renamed to `temp-<n>`, re-created, made primary when needed, and only then dropped.
- New unique indexes on existing tables are created `INACTIVE` (the `DUMP_INC_INDEXMODE` default); run `proutil -C idxbuild` after loading. Set `unique_index_mode="active"` to create them active. A new primary index is always created active.
- Area changes, multi-tenancy, table partitioning, constraints, encryption and buffer pool settings are not part of the delta; area and multi-tenancy differences are reported in `warnings`. The delta is a single file without the pre-deploy, trigger, post-deploy and offline sections.

## 4. Configure VS Code from GitHub

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and create `.vscode/mcp.json` in the project root:

```json
{
  "servers": {
    "openedge-schema": {
      "command": "uvx",
      "args": [
        "--constraints",
        "https://github.com/bfv/openedge-schema-mcp/releases/download/vX.Y.Z/constraints.txt",
        "--from",
        "git+https://github.com/bfv/openedge-schema-mcp.git@vX.Y.Z#subdirectory=openedge-schema-mcp",
        "openedge-schema-mcp"
      ],
      "env": {
        "OPENEDGE_PROJECT_FILE": "${workspaceFolder}/openedge-project.json",
        "OPENEDGE_SCHEMA_RELATIONS_DIR": "${workspaceFolder}/schema-relations"
      }
    }
  }
}
```

Installing from a Git tag does not use the project's `uv.lock`, so without `--constraints` the dependencies (such as `mcp`) resolve to their newest allowed versions whenever the cache is refreshed. Each release has a `constraints.txt` asset with the dependency versions the release was tested with; use the same tag in both URLs. Releases before the first one with this asset have no `constraints.txt`: leave out the two `--constraints` lines for those.

### 4.1 Use Python directly (without `uv/uvx`)

Install Python 3.12 or newer and Git. Create a virtual environment in the project root and install the release tag with `pip`; Git is required by `pip` to fetch the repository, and `pip` installs the package dependencies automatically.

On Windows, run:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -c https://github.com/bfv/openedge-schema-mcp/releases/download/vX.Y.Z/constraints.txt "git+https://github.com/bfv/openedge-schema-mcp.git@vX.Y.Z#subdirectory=openedge-schema-mcp"
```

On macOS or Linux, run:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -c https://github.com/bfv/openedge-schema-mcp/releases/download/vX.Y.Z/constraints.txt "git+https://github.com/bfv/openedge-schema-mcp.git@vX.Y.Z#subdirectory=openedge-schema-mcp"
```

Replace `vX.Y.Z` with a published release tag, in both places; `-c` installs the dependency versions the release was tested with. Then configure `.vscode/mcp.json` to run the virtual environment's Python directly. On Windows:

```json
{
  "servers": {
    "openedge-schema": {
      "command": "${workspaceFolder}\\.venv\\Scripts\\python.exe",
      "args": ["-m", "openedge_schema_mcp.server"],
      "env": {
        "OPENEDGE_PROJECT_FILE": "${workspaceFolder}/openedge-project.json",
        "OPENEDGE_SCHEMA_RELATIONS_DIR": "${workspaceFolder}/schema-relations"
      }
    }
  }
}
```

On macOS or Linux, set `command` to `${workspaceFolder}/.venv/bin/python`. Restart the MCP server from the VS Code MCP view after saving the configuration. To upgrade, install a different release tag and restart the server.

`OPENEDGE_SCHEMA_RELATIONS_DIR` sets the directory where `add_relationship` creates and updates `<database>.json` files. It overrides `schemaRelationsDirectory` in `openedge-project.json`; remove this environment variable when the project-file setting should control the catalog location. Replace `vX.Y.Z` with a published release tag. Pushing a `vX.Y.Z` tag starts the release workflow, which validates the tag, runs the test suite, and creates the GitHub release. For the `uvx` configuration in section 4, `uvx` downloads and caches the source from that exact tag. Restart the MCP server from the VS Code MCP view after saving this file.

To upgrade a `uvx` installation, change `vX.Y.Z` to the required release tag in both URLs, then restart the MCP server. For a Python installation, install the required release tag again as shown in section 4.1. Do not point production projects at `main`, because that would allow unreviewed server changes to alter the project setup.

### Local checkout alternative

For server development, put the directory containing the server's `pyproject.toml` at `tools/openedge-schema-mcp` and replace the GitHub configuration with:

```json
{
  "servers": {
    "openedge-schema": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "${workspaceFolder}/tools/openedge-schema-mcp",
        "openedge-schema-mcp"
      ],
      "env": {
        "OPENEDGE_PROJECT_FILE": "${workspaceFolder}/openedge-project.json",
        "OPENEDGE_SCHEMA_RELATIONS_DIR": "${workspaceFolder}/schema-relations"
      }
    }
  }
}
```

### 5. Use the tools from a prompt

Once VS Code shows the server as running, an assistant can inspect the configured schema. For example:

```text
Describe the OrderLine table in sports2020.
What is the relationship path from OrderLine to Customer?
Create a many-to-one relationship from OrderLine.OrderNum to Order.OrderNum in sports2020.
```

The last prompt invokes `add_relationship`. It validates the named databases, tables, and fields, then writes the relationship to `schema-relations/sports2020.json` (or the configured override). Repeating the same request does not create a duplicate.

## Available tools

- `list_databases`, `list_tables`, `describe_table`
- `get_table_context`, combining a table's full schema metadata with bounded configured relationship context
- `find_field`, `list_indexes`, `list_sequences`, `search_schema`
- `find_relationships`, with optional table and direction filtering
- `get_related_tables`, for direct or deeper relationships
- `find_relationship_path`, including paths across databases
- `suggest_relationships`, for relationship candidates to review
- `add_relationship`, to validate and add a relationship to the JSON catalog
- `compare_schema_files`, to compare two `.df` files
- `compare_schema_refs`, to compare one `.df` file across two Git refs

To keep responses small for the model, `describe_table`, `get_table_context` and `list_indexes` leave out attributes that are unset or at their default (pass `include_defaults=true` to `describe_table` or `get_table_context` for all of them). `list_tables`, `find_field`, `search_schema` and `suggest_relationships` return at most `limit` results (default 100) as `{"items": [...], "truncated": bool}`.

## Developing the server

See [openedge-schema-mcp/README.md](openedge-schema-mcp/README.md) for installing, testing, and running the Python package locally.