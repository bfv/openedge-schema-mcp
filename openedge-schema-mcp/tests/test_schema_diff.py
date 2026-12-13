import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from openedge_schema_mcp.schema import DatabaseSchema, parse_df_contents
from openedge_schema_mcp.schema_diff import compare_schema_files, compare_schema_refs

BASE_SCHEMA = """ADD TABLE "Customer"
  DESCRIPTION "Customers"

ADD TABLE "LegacyTable"

ADD FIELD "CustNum" OF "Customer" AS integer
  INITIAL "1500"
  MANDATORY

ADD FIELD "Address" OF "Customer" AS character
  FORMAT "x(30)"

ADD FIELD "Name" OF "Customer" AS character
  FORMAT "x(30)"

ADD FIELD "Obsolete" OF "Customer" AS integer

ADD INDEX "CustomerKey" ON "Customer"
  UNIQUE
  PRIMARY
  INDEX-FIELD "CustNum"

ADD SEQUENCE "NextCustomer"
  INITIAL 1
  INCREMENT 1

ADD SEQUENCE "NextLegacy"
  INITIAL 1
  INCREMENT 1
"""

TARGET_SCHEMA = """ADD TABLE "Customer"
  DESCRIPTION "Customers"

ADD TABLE "NewTable"

ADD FIELD "CustNum" OF "Customer" AS decimal
  INITIAL "2000"
  MANDATORY

ADD FIELD "Address" OF "Customer" AS character
  FORMAT "x(20)"

ADD FIELD "PreferredLanguage" OF "Customer" AS character
  FORMAT "x(20)"

ADD FIELD "Name" OF "Customer" AS character
  FORMAT "x(30)"
  INITIAL ""

ADD INDEX "CustomerKey" ON "Customer"
  UNIQUE
  PRIMARY
  INDEX-FIELD "CustNum"

ADD INDEX "CustomerName" ON "Customer"
  INDEX-FIELD "Name"

ADD INDEX "CustomerEmail" ON "Customer"
  UNIQUE
  INDEX-FIELD "Name"

ADD SEQUENCE "NextCustomer"
  INITIAL 1
  INCREMENT 1

ADD SEQUENCE "NextOrder"
  INITIAL 1
  INCREMENT 1
"""


# A compare function bound to a temporary directory: compare(base_text, target_text, **options).
CompareTexts = Callable[..., Any]


@pytest.fixture
def compare_texts(tmp_path: Path) -> CompareTexts:
    """Compare two .df texts written to tmp_path, with the delta .df included."""

    def compare(base: str, target: str, **options: Any) -> Any:
        base_path = tmp_path / "before.df"
        target_path = tmp_path / "after.df"
        base_path.write_bytes(base.encode("utf-8"))
        target_path.write_bytes(target.encode("utf-8"))
        return compare_schema_files(str(base_path), str(target_path), tmp_path, include_delta_df=True, **options)

    return compare


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project directory with inside.df (the base schema) and, next to it, outside.df (the target schema)."""
    project_directory = tmp_path / "project"
    project_directory.mkdir()
    (project_directory / "inside.df").write_text(BASE_SCHEMA, encoding="utf-8")
    (tmp_path / "outside.df").write_text(TARGET_SCHEMA, encoding="utf-8")
    return project_directory


# --------------------------------------------------------------------------- schema comparison


def test_compares_files_and_classifies_changes(tmp_path: Path) -> None:
    base_path = tmp_path / "before.df"
    target_path = tmp_path / "after.df"
    base_path.write_text(BASE_SCHEMA, encoding="utf-8")
    target_path.write_text(TARGET_SCHEMA, encoding="utf-8")

    result = compare_schema_files(str(base_path), str(target_path), tmp_path)

    assert result["source"]["mode"] == "files"
    assert "delta_df" not in result
    assert result["database"] == "after"
    customer = result["tables"]["modified"][0]
    modified_fields = {item["name"]: item for item in customer["fields"]["modified"]}
    changed_field = modified_fields["CustNum"]
    assert changed_field["changes"]["data_type"] == {"from": "integer", "to": "decimal"}
    assert changed_field["classification"] == "breaking"
    assert customer["fields"]["added"] == ["PreferredLanguage"]
    assert customer["fields"]["removed"] == ["Obsolete"]
    assert customer["fields"]["removed_classification"] == "breaking"
    assert modified_fields["Address"]["classification"] == "potential_data_migration"
    assert modified_fields["Name"]["classification"] == "potential_data_migration"
    assert customer["indexes"]["added"] == ["CustomerEmail", "CustomerName"]
    assert customer["indexes"]["primary_or_unique"]["added"] == ["CustomerEmail"]
    assert result["tables"]["removed"] == ["LegacyTable"]
    assert result["tables"]["added"] == ["NewTable"]
    assert result["sequences"]["added"] == ["NextOrder"]
    assert result["sequences"]["removed"] == ["NextLegacy"]
    assert changed_field["recreated"]
    assert customer["indexes"]["primary_or_unique"]["modified"] == ["CustomerKey"]
    assert result["summary"]["additive_changes"] == 4
    assert result["summary"]["potential_data_migrations"] == 2
    assert result["summary"]["breaking_changes"] == 6
    # Only sections with changes carry lists and classification texts.
    assert "renamed" not in customer["fields"]
    assert "renamed_classification" not in customer["fields"]
    assert "removed" not in customer["indexes"]
    assert "removed_classification" not in customer["indexes"]
    assert customer["indexes"]["primary_or_unique"] == {"added": ["CustomerEmail"], "modified": ["CustomerKey"]}
    assert "renamed" not in result["tables"]


def test_unchanged_schema_has_empty_sections(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.df"
    schema_path.write_text(BASE_SCHEMA, encoding="utf-8")

    result = compare_schema_files(str(schema_path), str(schema_path), tmp_path)

    assert result["tables"] == {}
    assert result["sequences"] == {}
    assert result["summary"] == {"additive_changes": 0, "potential_data_migrations": 0, "breaking_changes": 0}
    assert "warnings" not in result


def test_table_with_only_index_changes_has_no_fields_section(tmp_path: Path) -> None:
    target = BASE_SCHEMA.replace(
        'ADD SEQUENCE "NextCustomer"',
        'ADD INDEX "CustomerName" ON "Customer"\n  INDEX-FIELD "Name"\n\nADD SEQUENCE "NextCustomer"',
    )
    (tmp_path / "before.df").write_text(BASE_SCHEMA, encoding="utf-8")
    (tmp_path / "after.df").write_text(target, encoding="utf-8")

    result = compare_schema_files("before.df", "after.df", tmp_path)

    assert result["tables"]["modified"] == [
        {
            "name": "Customer",
            "indexes": {
                "added": ["CustomerName"],
                "added_details": [{"name": "CustomerName", "classification": "additive"}],
            },
        }
    ]
    assert result["sequences"] == {}


def test_generates_data_administration_delta_df(tmp_path: Path) -> None:
    base_content = """ADD TABLE "logeven"

ADD TABLE "removed_table"

ADD FIELD "cnaamcrea" OF "logeven" AS character
  FORMAT "X(20)"

ADD FIELD "ruser" OF "logeven" AS integer

ADD FIELD "cattr" OF "logeven" AS character

ADD INDEX "old_index" ON "logeven"
  INDEX-FIELD "cnaamcrea"

ADD SEQUENCE "old_sequence"
  INITIAL 1
  INCREMENT 1

ADD SEQUENCE "current_sequence"
  INITIAL 1
  INCREMENT 1
"""
    target_content = """ADD TABLE "aatest"
  AREA "Overig256"
  FROZEN
  DUMP-NAME "aatest"

ADD FIELD "id" OF "aatest" AS int64
  FORMAT "->,>>>,>>9"
  INITIAL "0"
  LABEL "id"
  POSITION 2
  MAX-WIDTH 8
  COLUMN-LABEL "id"
  ORDER 10

ADD TABLE "logeven"

ADD FIELD "cnaamcrea" OF "logeven" AS character
  FORMAT "X(32)"

ADD FIELD "ruser" OF "logeven" AS int64

ADD INDEX "new_index" ON "logeven"
  UNIQUE
  INDEX-FIELD "cnaamcrea"

ADD INDEX "old_index" ON "logeven"
  UNIQUE
  PRIMARY
  INDEX-FIELD "cnaamcrea"

ADD SEQUENCE "new_sequence"
  INITIAL 10
  INCREMENT 1

ADD SEQUENCE "current_sequence"
  INITIAL 1
  INCREMENT 5
"""
    base_path = tmp_path / "before.df"
    target_path = tmp_path / "after.df"
    # Written with CRLF on every platform: the delta uses the line endings of the target .df.
    base_path.write_bytes(base_content.replace("\n", "\r\n").encode("utf-8"))
    target_path.write_bytes(target_content.replace("\n", "\r\n").encode("utf-8"))

    result = compare_schema_files(str(base_path), str(target_path), tmp_path, include_delta_df=True)

    delta_df = result["delta_df"]
    assert isinstance(delta_df, str)
    assert 'ADD TABLE "aatest"\r\n  AREA "Overig256"\r\n  FROZEN' in delta_df
    assert 'UPDATE FIELD "cnaamcrea" OF "logeven"\r\n  FORMAT "X(32)"' in delta_df
    assert 'UPDATE FIELD "ruser" OF "logeven" AS int64' in delta_df
    assert 'DROP FIELD "cattr" OF "logeven"' in delta_df
    # The changed index is renamed out of the way and dropped after the new primary index exists.
    assert 'RENAME INDEX "old_index" TO "temp-10001" ON "logeven"' in delta_df
    assert 'ADD INDEX "old_index" ON "logeven"\r\n  UNIQUE\r\n  INDEX-FIELD "cnaamcrea" ASCENDING' in delta_df
    assert 'ADD INDEX "new_index" ON "logeven"\r\n  UNIQUE\r\n  INACTIVE' in delta_df
    assert 'UPDATE PRIMARY INDEX "old_index" ON "logeven"' in delta_df
    assert delta_df.index('UPDATE PRIMARY INDEX "old_index"') < delta_df.index('DROP INDEX "temp-10001" ON "logeven"')
    assert delta_df.index('DROP TABLE "removed_table"') < delta_df.index('ADD TABLE "aatest"')
    assert 'DROP TABLE "removed_table"' in delta_df
    assert 'DROP SEQUENCE "old_sequence"' in delta_df
    assert 'UPDATE SEQUENCE "current_sequence"\r\n  INCREMENT 5' in delta_df
    assert 'ADD SEQUENCE "new_sequence"' in delta_df
    assert "PSC\r\ncpstream=UTF-8\r\n.\r\n" in delta_df
    definition_bytes = delta_df.split("PSC\r\n", maxsplit=1)[0].encode("utf-8")
    footer = int(delta_df.rsplit("\r\n", maxsplit=2)[-2])
    assert footer == len(definition_bytes)


def test_resolves_relative_schema_files_against_the_project_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_directory = tmp_path / "project"
    schema_directory = project_directory / "schema"
    schema_directory.mkdir(parents=True)
    (schema_directory / "before.df").write_text(BASE_SCHEMA, encoding="utf-8")
    (schema_directory / "after.df").write_text(TARGET_SCHEMA, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    result = compare_schema_files("schema/before.df", "schema/after.df", project_directory)

    assert result["source"]["base"] == str((schema_directory / "before.df").resolve())
    assert result["source"]["target"] == str((schema_directory / "after.df").resolve())


@pytest.mark.parametrize("target", ["absolute", "../outside.df", "sub/../../outside.df"])
def test_rejects_target_schema_files_outside_the_project_directory(project: Path, target: str) -> None:
    if target == "absolute":
        target = str(project.parent / "outside.df")

    with pytest.raises(ValueError, match="target_schema_file must be inside the project directory"):
        compare_schema_files("inside.df", target, project)


def test_rejects_base_schema_files_outside_the_project_directory(project: Path) -> None:
    with pytest.raises(ValueError, match="base_schema_file must be inside the project directory"):
        compare_schema_files(str(project.parent / "outside.df"), "inside.df", project)


def test_rejects_symlinks_that_leave_the_project_directory(project: Path) -> None:
    try:
        (project / "link.df").symlink_to(project.parent / "outside.df")
    except OSError:
        pytest.skip("Creating symbolic links is not permitted here.")

    with pytest.raises(ValueError, match="target_schema_file must be inside the project directory"):
        compare_schema_files("inside.df", "link.df", project)


def test_allow_outside_project_reads_files_elsewhere(project: Path) -> None:
    result = compare_schema_files("inside.df", "../outside.df", project, allow_outside_project=True)

    assert result["source"]["target"] == str((project.parent / "outside.df").resolve())


def test_rejects_non_df_files() -> None:
    with pytest.raises(ValueError, match=r"target_schema_file must identify a \.df file"):
        compare_schema_files("before.df", "after.txt", ".")


# --------------------------------------------------------------------------- Git refs


def test_compares_git_refs_without_changing_working_tree(tmp_path: Path) -> None:
    _init_repository(tmp_path)
    schema_path = tmp_path / "db" / "schema.df"
    schema_path.parent.mkdir()
    schema_path.write_text(BASE_SCHEMA, encoding="utf-8")
    base_ref = _commit(tmp_path, "base")
    schema_path.write_text(TARGET_SCHEMA, encoding="utf-8")
    target_ref = _commit(tmp_path, "target")
    before_status = _git(tmp_path, "status", "--porcelain")

    result = compare_schema_refs(base_ref, target_ref, "db/schema.df", tmp_path)

    assert result["source"]["mode"] == "git_refs"
    assert result["source"]["base"] == f"{base_ref}:db/schema.df"
    assert _git(tmp_path, "status", "--porcelain") == before_status


def test_git_repository_comes_from_the_project_directory_not_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The project lives in a subdirectory of its repository; the process runs in another repository
    # (as with `uv run --directory <tool dir>`), which must not be used.
    root = tmp_path / "repository"
    root.mkdir()
    _init_repository(root)
    project_directory = root / "app"
    schema_path = project_directory / "db" / "schema.df"
    schema_path.parent.mkdir(parents=True)
    schema_path.write_text(BASE_SCHEMA, encoding="utf-8")
    base_ref = _commit(root, "base")
    schema_path.write_text(TARGET_SCHEMA, encoding="utf-8")
    target_ref = _commit(root, "target")
    other = tmp_path / "other"
    other.mkdir()
    _init_repository(other)
    monkeypatch.chdir(other)

    result = compare_schema_refs(base_ref, target_ref, "db/schema.df", project_directory)

    assert result["source"]["base"] == f"{base_ref}:app/db/schema.df"
    assert result["source"]["target"] == f"{target_ref}:app/db/schema.df"
    assert result["database"] == "schema"


def test_reports_missing_git_schema_with_ref_and_path(tmp_path: Path) -> None:
    _init_repository(tmp_path)
    (tmp_path / "schema.df").write_text(BASE_SCHEMA, encoding="utf-8")
    _commit(tmp_path, "base")

    with pytest.raises(ValueError, match=r"missing-ref:schema\.df"):
        compare_schema_refs("missing-ref", "HEAD", "schema.df", tmp_path)


def test_reports_project_directory_outside_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Stop Git from finding a repository above the temporary directory.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent.resolve()))

    with pytest.raises(ValueError, match="requires the project directory to be in a Git repository"):
        compare_schema_refs("main", "HEAD", "schema.df", tmp_path)


def test_git_timeout_becomes_value_error() -> None:
    timeout = subprocess.TimeoutExpired(["git"], 30)
    with (
        patch("openedge_schema_mcp.schema_diff.subprocess.run", side_effect=timeout),
        pytest.raises(ValueError, match="did not respond within 30 seconds"),
    ):
        compare_schema_refs("main", "HEAD", "schema.df", ".")


def test_reads_git_blobs_with_cat_file_and_a_timeout() -> None:
    completed = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
    with patch("openedge_schema_mcp.schema_diff.subprocess.run", return_value=completed) as run:
        compare_schema_refs("--output=x", "HEAD", "schema.df", ".")

    commands = [call.args[0] for call in run.call_args_list]
    assert commands[1] == ["git", "cat-file", "blob", "--end-of-options", "--output=x:schema.df"]
    assert all(call.kwargs["timeout"] == 30 for call in run.call_args_list)


@pytest.mark.parametrize("schema_file", ["../schema.df", "/schema.df", "C:/schema.df"])
def test_rejects_git_paths_outside_the_project_directory(schema_file: str) -> None:
    with pytest.raises(ValueError, match="relative to the project directory"):
        compare_schema_refs("main", "feature", schema_file, ".")


def test_rejects_empty_refs() -> None:
    with pytest.raises(ValueError, match="base_ref must not be empty"):
        compare_schema_refs(" ", "feature", "schema.df", ".")


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True, text=True).stdout


def _init_repository(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Schema Test")
    # A throwaway repository: do not sign its commits with the developer's global signing key.
    _git(root, "config", "commit.gpgsign", "false")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", ".")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD").strip()


# --------------------------------------------------------------------------- incremental dump
# Behaviour taken from prodict/dump/_dmpincr.p in the OpenEdge ADE sources.


def _snapshot(schema: DatabaseSchema) -> dict[str, object]:
    """The parts of a schema that the delta .df must reproduce."""
    tables = {}
    for table in schema.tables.values():
        tables[table.name.casefold()] = {
            "name": table.name,
            "description": table.description or None,
            "dump_name": table.dump_name,
            "fields": {
                item.name.casefold(): (
                    item.name,
                    item.data_type,
                    item.extent,
                    item.format,
                    item.initial,
                    item.label,
                    item.decimals,
                    item.mandatory,
                    item.case_sensitive,
                    item.description or None,
                )
                for item in table.fields
            },
            "indexes": {
                index.name.casefold(): (
                    index.name,
                    index.unique,
                    index.primary,
                    index.word,
                    [
                        (component.name.casefold(), component.ascending, component.abbreviated)
                        for component in index.components
                    ],
                )
                for index in table.indexes
            },
        }
    sequences = {
        item.name.casefold(): (item.name, item.initial, item.increment, item.minimum, item.maximum, item.cycle_on_limit)
        for item in schema.sequences
    }
    return {"tables": tables, "sequences": sequences}


@pytest.fixture
def delta_reproducing_target(compare_texts: CompareTexts) -> Callable[..., str]:
    """Return the delta .df from base to target, after checking that loading it on base gives target."""

    def check(base: str, target: str, **options: Any) -> str:
        result = compare_texts(base, target, unique_index_mode="active", **options)
        delta_df = str(result["delta_df"])
        upgraded = parse_df_contents("demo", (base + "\n" + delta_df).encode("utf-8"), "demo.df")
        expected = parse_df_contents("demo", target.encode("utf-8"), "demo.df")
        assert _snapshot(upgraded) == _snapshot(expected), delta_df
        return delta_df

    return check


def test_renames_from_rename_definitions_keep_data(
    delta_reproducing_target: Callable[..., str], compare_texts: CompareTexts
) -> None:
    base = """ADD TABLE "Client"

ADD FIELD "Nr" OF "Client" AS integer
  FORMAT ">>>9"
  INITIAL "0"

ADD FIELD "Naam" OF "Client" AS character
  FORMAT "x(30)"
  INITIAL ""

ADD INDEX "ClientNr" ON "Client"
  UNIQUE
  PRIMARY
  INDEX-FIELD "Nr" ASCENDING

ADD SEQUENCE "NextClient"
  INITIAL 1
  INCREMENT 1
  CYCLE-ON-LIMIT no
"""
    target = (
        base.replace('"Client"', '"Customer"')
        .replace('"Naam"', '"Name"')
        .replace('"ClientNr"', '"CustomerNum"')
        .replace('"NextClient"', '"NextCustomer"')
    )
    renames = ["T,Client,Customer", "F,Customer,Naam,Name", "S,NextClient,NextCustomer"]

    delta_df = delta_reproducing_target(base, target, renames=renames)
    result = compare_texts(base, target, renames=renames)

    assert 'RENAME TABLE "Client" TO "Customer"' in delta_df
    assert 'RENAME FIELD "Naam" OF "Customer" TO "Name"' in delta_df
    assert 'RENAME INDEX "ClientNr" TO "CustomerNum" ON "Customer"' in delta_df
    assert 'RENAME SEQUENCE "NextClient" TO "NextCustomer"' in delta_df
    assert "DROP" not in delta_df
    assert result["tables"]["renamed"] == [{"from": "Client", "to": "Customer"}]
    assert result["tables"]["modified"][0]["fields"]["renamed"] == [{"from": "Naam", "to": "Name"}]


def test_without_rename_definitions_missing_objects_are_dropped(delta_reproducing_target: Callable[..., str]) -> None:
    base = 'ADD TABLE "T"\n\nADD FIELD "old" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'
    target = 'ADD TABLE "T"\n\nADD FIELD "new" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'

    delta_df = delta_reproducing_target(base, target)

    assert 'ADD FIELD "new" OF "T" AS character' in delta_df
    assert 'DROP FIELD "old" OF "T"' in delta_df


def test_extent_change_recreates_field(
    delta_reproducing_target: Callable[..., str], compare_texts: CompareTexts
) -> None:
    base = (
        'ADD TABLE "T"\n\n'
        'ADD FIELD "amount" OF "T" AS decimal\n  FORMAT "->>9.99"\n  INITIAL "0"\n  DECIMALS 2\n  EXTENT 3\n'
    )
    target = base.replace("EXTENT 3", "EXTENT 5").replace("DECIMALS 2", "DECIMALS 0")

    delta_df = delta_reproducing_target(base, target)
    amount = compare_texts(base, target)["tables"]["modified"][0]["fields"]["modified"][0]

    assert 'DROP FIELD "amount" OF "T"\n\nADD FIELD "amount" OF "T" AS decimal' in delta_df
    assert "EXTENT 5" in delta_df
    assert amount["changes"]["extent"] == {"from": 3, "to": 5}
    assert amount["changes"]["decimals"] == {"from": 2, "to": 0}
    assert amount["classification"] == "breaking"


def test_type_change_of_indexed_field_renames_it_out_of_the_way(delta_reproducing_target: Callable[..., str]) -> None:
    base = """ADD TABLE "T"

ADD FIELD "code" OF "T" AS integer
  FORMAT ">>9"
  INITIAL "0"

ADD INDEX "Code" ON "T"
  UNIQUE
  PRIMARY
  INDEX-FIELD "code" ASCENDING
"""
    target = base.replace("AS integer", "AS character").replace('">>9"', '"x(3)"').replace('"0"', '""')

    delta_df = delta_reproducing_target(base, target)

    assert 'RENAME FIELD "code" OF "T" TO "Z_code01"' in delta_df
    assert 'ADD FIELD "code" OF "T" AS character' in delta_df
    assert delta_df.index('UPDATE PRIMARY INDEX "Code"') < delta_df.index('DROP INDEX "temp-')
    assert delta_df.index('DROP INDEX "temp-') < delta_df.index('DROP FIELD "Z_code01" OF "T"')


def test_integer_to_int64_is_changed_in_place(delta_reproducing_target: Callable[..., str]) -> None:
    base = (
        'ADD TABLE "T"\n\n'
        'ADD FIELD "id" OF "T" AS integer\n  FORMAT ">>9"\n  INITIAL "0"\n\n'
        'ADD INDEX "id" ON "T"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "id" ASCENDING\n'
    )
    target = base.replace("AS integer", "AS int64")

    delta_df = delta_reproducing_target(base, target)

    assert 'UPDATE FIELD "id" OF "T" AS int64' in delta_df
    assert "INDEX" not in delta_df.split("UPDATE FIELD", 1)[1]


def test_case_sensitivity_change_recreates_index(delta_reproducing_target: Callable[..., str]) -> None:
    base = (
        'ADD TABLE "T"\n\n'
        'ADD FIELD "code" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n\n'
        'ADD INDEX "Code" ON "T"\n  PRIMARY\n  INDEX-FIELD "code" ASCENDING\n'
    )
    target = base.replace('INITIAL ""\n', 'INITIAL ""\n  CASE-SENSITIVE\n')

    delta_df = delta_reproducing_target(base, target)

    assert 'DROP INDEX "Code" ON "T"' in delta_df
    assert 'UPDATE FIELD "code" OF "T"\n  CASE-SENSITIVE' in delta_df
    assert 'ADD INDEX "Code" ON "T"' in delta_df


def test_multiline_and_quoted_values_are_written_correctly(delta_reproducing_target: Callable[..., str]) -> None:
    base = 'ADD TABLE "T"\n  DESCRIPTION "old"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'
    target = (
        'ADD TABLE "T"\n  DESCRIPTION "line one\nline two"\n\n'
        'ADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n  VALEXP "a <> """""\n'
    )

    delta_df = delta_reproducing_target(base, target)

    assert 'UPDATE TABLE "T"\n  DESCRIPTION "line one\nline two"' in delta_df
    assert 'VALEXP "a <> """""' in delta_df


def test_detects_changes_that_the_regex_parser_missed(compare_texts: CompareTexts) -> None:
    base = 'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n  COLUMN-LABEL "A"\n'
    target = base.replace('"A"', '"Column A"')

    result = compare_texts(base, target)
    column = result["tables"]["modified"][0]["fields"]["modified"][0]

    assert column["changes"]["column_label"] == {"from": "A", "to": "Column A"}
    assert 'UPDATE FIELD "a" OF "T"\n  COLUMN-LABEL "Column A"' in result["delta_df"]


def test_sports2020_round_trip(delta_reproducing_target: Callable[..., str], sports_schema_file: Path) -> None:
    sports = sports_schema_file.read_text(encoding="utf-8")
    definitions = sports.split("\n.\nPSC", 1)[0] + "\n"
    target = (
        definitions.replace('NON-US field."\n  FORMAT "x(20)"', 'NON-US field."\n  FORMAT "x(30)"', 1).replace(
            "  INCREMENT 5\n", "  INCREMENT 10\n", 1
        )
        + 'ADD TABLE "Audit"\n  AREA "Data Area"\n  DUMP-NAME "audit"\n\n'
        'ADD FIELD "AuditId" OF "Audit" AS int64\n'
        '  FORMAT "->,>>>,>>9"\n  INITIAL "0"\n  POSITION 2\n  ORDER 10\n\n'
        'ADD INDEX "AuditId" ON "Audit"\n'
        '  AREA "Index Area"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "AuditId" ASCENDING\n'
    )

    delta_df = delta_reproducing_target(definitions, target)

    assert 'UPDATE FIELD "Phone" OF "BillTo"\n  FORMAT "x(30)"' in delta_df
    assert 'ADD TABLE "Audit"' in delta_df
    assert "INCREMENT 10" in delta_df


@pytest.mark.parametrize(
    ("options", "message"),
    [({"renames": ["X,a,b"]}, "Invalid rename definition"), ({"unique_index_mode": "maybe"}, "unique_index_mode")],
    ids=["rename_definition", "index_mode"],
)
def test_rejects_invalid_rename_definitions_and_index_mode(
    compare_texts: CompareTexts, options: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        compare_texts('ADD TABLE "T"\n', 'ADD TABLE "T"\n', **options)


def test_new_table_renamed_in_the_target_is_found_by_its_new_name(compare_texts: CompareTexts) -> None:
    # The target .df renames a table it adds; the delta looks its definitions up by the new names.
    # (The definition texts themselves still carry the name the table was added with.)
    base = 'ADD TABLE "T"\n'
    target = (
        'ADD TABLE "T"\n\nADD TABLE "Draft"\n\nADD FIELD "a" OF "Draft" AS character\n  FORMAT "x(8)"\n\n'
        'ADD INDEX "Key" ON "Draft"\n  PRIMARY\n  INDEX-FIELD "a" ASCENDING\n\n'
        'RENAME TABLE "draft" TO "Final"\n'
    )

    result = compare_texts(base, target)

    assert result["tables"]["added"] == ["Final"]
    assert 'INDEX-FIELD "a" ASCENDING' in result["delta_df"]
