from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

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


class SchemaVersionDiffTests(unittest.TestCase):
    def test_compares_files_and_classifies_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base_path = Path(directory) / "before.df"
            target_path = Path(directory) / "after.df"
            base_path.write_text(BASE_SCHEMA, encoding="utf-8")
            target_path.write_text(TARGET_SCHEMA, encoding="utf-8")

            result = compare_schema_files(str(base_path), str(target_path), directory)

        self.assertEqual("files", result["source"]["mode"])
        self.assertNotIn("delta_df", result)
        self.assertEqual("after", result["database"])
        customer = result["tables"]["modified"][0]
        changed_field = next(field for field in customer["fields"]["modified"] if field["name"] == "CustNum")
        self.assertEqual({"from": "integer", "to": "decimal"}, changed_field["changes"]["data_type"])
        self.assertEqual("breaking", changed_field["classification"])
        self.assertEqual(["PreferredLanguage"], customer["fields"]["added"])
        self.assertEqual(["Obsolete"], customer["fields"]["removed"])
        self.assertEqual("breaking", customer["fields"]["removed_classification"])
        self.assertEqual(
            "potential_data_migration",
            next(field for field in customer["fields"]["modified"] if field["name"] == "Address")["classification"],
        )
        self.assertEqual(
            "potential_data_migration",
            next(field for field in customer["fields"]["modified"] if field["name"] == "Name")["classification"],
        )
        self.assertEqual(["CustomerEmail", "CustomerName"], customer["indexes"]["added"])
        self.assertEqual(["CustomerEmail"], customer["indexes"]["primary_or_unique"]["added"])
        self.assertEqual(["LegacyTable"], result["tables"]["removed"])
        self.assertEqual(["NewTable"], result["tables"]["added"])
        self.assertEqual(["NextOrder"], result["sequences"]["added"])
        self.assertEqual(["NextLegacy"], result["sequences"]["removed"])
        self.assertTrue(changed_field["recreated"])
        self.assertEqual(["CustomerKey"], customer["indexes"]["primary_or_unique"]["modified"])
        self.assertEqual(4, result["summary"]["additive_changes"])
        self.assertEqual(2, result["summary"]["potential_data_migrations"])
        self.assertEqual(6, result["summary"]["breaking_changes"])
        # Only sections with changes carry lists and classification texts.
        self.assertNotIn("renamed", customer["fields"])
        self.assertNotIn("renamed_classification", customer["fields"])
        self.assertNotIn("removed", customer["indexes"])
        self.assertNotIn("removed_classification", customer["indexes"])
        self.assertEqual(
            {"added": ["CustomerEmail"], "modified": ["CustomerKey"]}, customer["indexes"]["primary_or_unique"]
        )
        self.assertNotIn("renamed", result["tables"])

    def test_unchanged_schema_has_empty_sections(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            schema_path = Path(directory) / "schema.df"
            schema_path.write_text(BASE_SCHEMA, encoding="utf-8")

            result = compare_schema_files(str(schema_path), str(schema_path), directory)

        self.assertEqual({}, result["tables"])
        self.assertEqual({}, result["sequences"])
        self.assertEqual(
            {"additive_changes": 0, "potential_data_migrations": 0, "breaking_changes": 0}, result["summary"]
        )
        self.assertNotIn("warnings", result)

    def test_table_with_only_index_changes_has_no_fields_section(self) -> None:
        target = BASE_SCHEMA.replace(
            'ADD SEQUENCE "NextCustomer"',
            'ADD INDEX "CustomerName" ON "Customer"\n  INDEX-FIELD "Name"\n\nADD SEQUENCE "NextCustomer"',
        )
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "before.df").write_text(BASE_SCHEMA, encoding="utf-8")
            (Path(directory) / "after.df").write_text(target, encoding="utf-8")

            result = compare_schema_files("before.df", "after.df", directory)

        self.assertEqual(
            [
                {
                    "name": "Customer",
                    "indexes": {
                        "added": ["CustomerName"],
                        "added_details": [{"name": "CustomerName", "classification": "additive"}],
                    },
                }
            ],
            result["tables"]["modified"],
        )
        self.assertEqual({}, result["sequences"])

    def test_generates_data_administration_delta_df(self) -> None:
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
        with tempfile.TemporaryDirectory() as directory:
            base_path = Path(directory) / "before.df"
            target_path = Path(directory) / "after.df"
            # Written with CRLF on every platform: the delta uses the line endings of the target .df.
            base_path.write_bytes(base_content.replace("\n", "\r\n").encode("utf-8"))
            target_path.write_bytes(target_content.replace("\n", "\r\n").encode("utf-8"))

            result = compare_schema_files(str(base_path), str(target_path), directory, include_delta_df=True)

        delta_df = result["delta_df"]
        self.assertIsInstance(delta_df, str)
        self.assertIn('ADD TABLE "aatest"\r\n  AREA "Overig256"\r\n  FROZEN', delta_df)
        self.assertIn('UPDATE FIELD "cnaamcrea" OF "logeven"\r\n  FORMAT "X(32)"', delta_df)
        self.assertIn('UPDATE FIELD "ruser" OF "logeven" AS int64', delta_df)
        self.assertIn('DROP FIELD "cattr" OF "logeven"', delta_df)
        # The changed index is renamed out of the way and dropped after the new primary index exists.
        self.assertIn('RENAME INDEX "old_index" TO "temp-10001" ON "logeven"', delta_df)
        self.assertIn('ADD INDEX "old_index" ON "logeven"\r\n  UNIQUE\r\n  INDEX-FIELD "cnaamcrea" ASCENDING', delta_df)
        self.assertIn('ADD INDEX "new_index" ON "logeven"\r\n  UNIQUE\r\n  INACTIVE', delta_df)
        self.assertIn('UPDATE PRIMARY INDEX "old_index" ON "logeven"', delta_df)
        self.assertLess(
            delta_df.index('UPDATE PRIMARY INDEX "old_index"'),
            delta_df.index('DROP INDEX "temp-10001" ON "logeven"'),
        )
        self.assertLess(delta_df.index('DROP TABLE "removed_table"'), delta_df.index('ADD TABLE "aatest"'))
        self.assertIn('DROP TABLE "removed_table"', delta_df)
        self.assertIn('DROP SEQUENCE "old_sequence"', delta_df)
        self.assertIn('UPDATE SEQUENCE "current_sequence"\r\n  INCREMENT 5', delta_df)
        self.assertIn('ADD SEQUENCE "new_sequence"', delta_df)
        self.assertIn("PSC\r\ncpstream=UTF-8\r\n.\r\n", delta_df)
        definition_bytes = delta_df.split("PSC\r\n", maxsplit=1)[0].encode("utf-8")
        footer = int(delta_df.rsplit("\r\n", maxsplit=2)[-2])
        self.assertEqual(len(definition_bytes), footer)

    def test_resolves_relative_schema_files_against_the_project_directory(self) -> None:
        with tempfile.TemporaryDirectory() as project, tempfile.TemporaryDirectory() as elsewhere:
            schema_directory = Path(project) / "schema"
            schema_directory.mkdir()
            (schema_directory / "before.df").write_text(BASE_SCHEMA, encoding="utf-8")
            (schema_directory / "after.df").write_text(TARGET_SCHEMA, encoding="utf-8")

            with _working_directory(Path(elsewhere)):
                result = compare_schema_files("schema/before.df", "schema/after.df", project)

        self.assertEqual(str((schema_directory / "before.df").resolve()), result["source"]["base"])
        self.assertEqual(str((schema_directory / "after.df").resolve()), result["source"]["target"])

    def test_rejects_schema_files_outside_the_project_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (project / "inside.df").write_text(BASE_SCHEMA, encoding="utf-8")
            outside = Path(directory) / "outside.df"
            outside.write_text(TARGET_SCHEMA, encoding="utf-8")

            for target in (str(outside), "../outside.df", "sub/../../outside.df"):
                with (
                    self.subTest(target),
                    self.assertRaisesRegex(ValueError, "target_schema_file must be inside the project directory"),
                ):
                    compare_schema_files("inside.df", target, project)
            with self.assertRaisesRegex(ValueError, "base_schema_file must be inside the project directory"):
                compare_schema_files(str(outside), "inside.df", project)

    def test_rejects_symlinks_that_leave_the_project_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (project / "inside.df").write_text(BASE_SCHEMA, encoding="utf-8")
            outside = Path(directory) / "outside.df"
            outside.write_text(TARGET_SCHEMA, encoding="utf-8")
            try:
                (project / "link.df").symlink_to(outside)
            except OSError:
                self.skipTest("Creating symbolic links is not permitted here.")

            with self.assertRaisesRegex(ValueError, "target_schema_file must be inside the project directory"):
                compare_schema_files("inside.df", "link.df", project)

    def test_allow_outside_project_reads_files_elsewhere(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (project / "inside.df").write_text(BASE_SCHEMA, encoding="utf-8")
            outside = Path(directory) / "outside.df"
            outside.write_text(TARGET_SCHEMA, encoding="utf-8")

            result = compare_schema_files("inside.df", "../outside.df", project, allow_outside_project=True)

        self.assertEqual(str(outside.resolve()), result["source"]["target"])

    def test_rejects_non_df_files(self) -> None:
        with self.assertRaisesRegex(ValueError, "target_schema_file must identify a .df file"):
            compare_schema_files("before.df", "after.txt", ".")

    def test_compares_git_refs_without_changing_working_tree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _init_repository(root)
            schema_path = root / "db" / "schema.df"
            schema_path.parent.mkdir()
            schema_path.write_text(BASE_SCHEMA, encoding="utf-8")
            base_ref = _commit(root, "base")
            schema_path.write_text(TARGET_SCHEMA, encoding="utf-8")
            target_ref = _commit(root, "target")
            before_status = _git(root, "status", "--porcelain")

            result = compare_schema_refs(base_ref, target_ref, "db/schema.df", root)

            after_status = _git(root, "status", "--porcelain")

        self.assertEqual("git_refs", result["source"]["mode"])
        self.assertEqual(f"{base_ref}:db/schema.df", result["source"]["base"])
        self.assertEqual(before_status, after_status)

    def test_git_repository_comes_from_the_project_directory_not_the_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as other:
            # The project lives in a subdirectory of its repository; the process runs in another repository
            # (as with `uv run --directory <tool dir>`), which must not be used.
            root = Path(directory)
            _init_repository(root)
            project = root / "app"
            schema_path = project / "db" / "schema.df"
            schema_path.parent.mkdir(parents=True)
            schema_path.write_text(BASE_SCHEMA, encoding="utf-8")
            base_ref = _commit(root, "base")
            schema_path.write_text(TARGET_SCHEMA, encoding="utf-8")
            target_ref = _commit(root, "target")
            _init_repository(Path(other))

            with _working_directory(Path(other)):
                result = compare_schema_refs(base_ref, target_ref, "db/schema.df", project)

        self.assertEqual(f"{base_ref}:app/db/schema.df", result["source"]["base"])
        self.assertEqual(f"{target_ref}:app/db/schema.df", result["source"]["target"])
        self.assertEqual("schema", result["database"])

    def test_reports_missing_git_schema_with_ref_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _init_repository(root)
            (root / "schema.df").write_text(BASE_SCHEMA, encoding="utf-8")
            _commit(root, "base")

            with self.assertRaisesRegex(ValueError, "missing-ref:schema.df"):
                compare_schema_refs("missing-ref", "HEAD", "schema.df", root)

    def test_reports_project_directory_outside_git(self) -> None:
        # Stop Git from finding a repository above the temporary directory.
        ceiling = str(Path(tempfile.gettempdir()).resolve())
        with (
            tempfile.TemporaryDirectory(dir=ceiling) as directory,
            patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": ceiling}),
            self.assertRaisesRegex(ValueError, "requires the project directory to be in a Git repository"),
        ):
            compare_schema_refs("main", "HEAD", "schema.df", directory)

    def test_git_timeout_becomes_value_error(self) -> None:
        timeout = subprocess.TimeoutExpired(["git"], 30)
        with (
            patch("openedge_schema_mcp.schema_diff.subprocess.run", side_effect=timeout),
            self.assertRaisesRegex(ValueError, "did not respond within 30 seconds"),
        ):
            compare_schema_refs("main", "HEAD", "schema.df", ".")

    def test_reads_git_blobs_with_cat_file_and_a_timeout(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with patch("openedge_schema_mcp.schema_diff.subprocess.run", return_value=completed) as run:
            compare_schema_refs("--output=x", "HEAD", "schema.df", ".")

        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(["git", "cat-file", "blob", "--end-of-options", "--output=x:schema.df"], commands[1])
        self.assertTrue(all(call.kwargs["timeout"] == 30 for call in run.call_args_list))

    def test_rejects_git_paths_outside_the_project_directory(self) -> None:
        for schema_file in ("../schema.df", "/schema.df", "C:/schema.df"):
            with self.subTest(schema_file), self.assertRaisesRegex(ValueError, "relative to the project directory"):
                compare_schema_refs("main", "feature", schema_file, ".")

    def test_rejects_empty_refs(self) -> None:
        with self.assertRaisesRegex(ValueError, "base_ref must not be empty"):
            compare_schema_refs(" ", "feature", "schema.df", ".")


@contextmanager
def _working_directory(directory: Path) -> Iterator[None]:
    original = Path.cwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(original)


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


def _compare_texts(base: str, target: str, **options: object) -> dict[str, object]:
    with tempfile.TemporaryDirectory() as directory:
        base_path = Path(directory) / "before.df"
        target_path = Path(directory) / "after.df"
        base_path.write_bytes(base.encode("utf-8"))
        target_path.write_bytes(target.encode("utf-8"))
        return compare_schema_files(str(base_path), str(target_path), directory, include_delta_df=True, **options)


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


class IncrementalDumpTests(unittest.TestCase):
    """Behaviour taken from prodict/dump/_dmpincr.p in the OpenEdge ADE sources."""

    def assert_delta_reproduces_target(self, base: str, target: str, **options: object) -> str:
        result = _compare_texts(base, target, unique_index_mode="active", **options)
        delta_df = str(result["delta_df"])
        upgraded = parse_df_contents("demo", (base + "\n" + delta_df).encode("utf-8"), "demo.df")
        expected = parse_df_contents("demo", target.encode("utf-8"), "demo.df")
        self.assertEqual(_snapshot(expected), _snapshot(upgraded), delta_df)
        return delta_df

    def test_renames_from_rename_definitions_keep_data(self) -> None:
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

        delta_df = self.assert_delta_reproduces_target(
            base, target, renames=["T,Client,Customer", "F,Customer,Naam,Name", "S,NextClient,NextCustomer"]
        )
        result = _compare_texts(
            base, target, renames=["T,Client,Customer", "F,Customer,Naam,Name", "S,NextClient,NextCustomer"]
        )

        self.assertIn('RENAME TABLE "Client" TO "Customer"', delta_df)
        self.assertIn('RENAME FIELD "Naam" OF "Customer" TO "Name"', delta_df)
        self.assertIn('RENAME INDEX "ClientNr" TO "CustomerNum" ON "Customer"', delta_df)
        self.assertIn('RENAME SEQUENCE "NextClient" TO "NextCustomer"', delta_df)
        self.assertNotIn("DROP", delta_df)
        self.assertEqual([{"from": "Client", "to": "Customer"}], result["tables"]["renamed"])
        self.assertEqual([{"from": "Naam", "to": "Name"}], result["tables"]["modified"][0]["fields"]["renamed"])

    def test_without_rename_definitions_missing_objects_are_dropped(self) -> None:
        base = 'ADD TABLE "T"\n\nADD FIELD "old" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'
        target = 'ADD TABLE "T"\n\nADD FIELD "new" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'

        delta_df = self.assert_delta_reproduces_target(base, target)

        self.assertIn('ADD FIELD "new" OF "T" AS character', delta_df)
        self.assertIn('DROP FIELD "old" OF "T"', delta_df)

    def test_extent_change_recreates_field(self) -> None:
        base = (
            'ADD TABLE "T"\n\n'
            'ADD FIELD "amount" OF "T" AS decimal\n  FORMAT "->>9.99"\n  INITIAL "0"\n  DECIMALS 2\n  EXTENT 3\n'
        )
        target = base.replace("EXTENT 3", "EXTENT 5").replace("DECIMALS 2", "DECIMALS 0")

        delta_df = self.assert_delta_reproduces_target(base, target)
        field = _compare_texts(base, target)["tables"]["modified"][0]["fields"]["modified"][0]

        self.assertIn('DROP FIELD "amount" OF "T"\n\nADD FIELD "amount" OF "T" AS decimal', delta_df)
        self.assertIn("EXTENT 5", delta_df)
        self.assertEqual({"from": 3, "to": 5}, field["changes"]["extent"])
        self.assertEqual({"from": 2, "to": 0}, field["changes"]["decimals"])
        self.assertEqual("breaking", field["classification"])

    def test_type_change_of_indexed_field_renames_it_out_of_the_way(self) -> None:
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

        delta_df = self.assert_delta_reproduces_target(base, target)

        self.assertIn('RENAME FIELD "code" OF "T" TO "Z_code01"', delta_df)
        self.assertIn('ADD FIELD "code" OF "T" AS character', delta_df)
        self.assertLess(delta_df.index('UPDATE PRIMARY INDEX "Code"'), delta_df.index('DROP INDEX "temp-'))
        self.assertLess(delta_df.index('DROP INDEX "temp-'), delta_df.index('DROP FIELD "Z_code01" OF "T"'))

    def test_integer_to_int64_is_changed_in_place(self) -> None:
        base = (
            'ADD TABLE "T"\n\n'
            'ADD FIELD "id" OF "T" AS integer\n  FORMAT ">>9"\n  INITIAL "0"\n\n'
            'ADD INDEX "id" ON "T"\n  UNIQUE\n  PRIMARY\n  INDEX-FIELD "id" ASCENDING\n'
        )
        target = base.replace("AS integer", "AS int64")

        delta_df = self.assert_delta_reproduces_target(base, target)

        self.assertIn('UPDATE FIELD "id" OF "T" AS int64', delta_df)
        self.assertNotIn("INDEX", delta_df.split("UPDATE FIELD", 1)[1])

    def test_case_sensitivity_change_recreates_index(self) -> None:
        base = (
            'ADD TABLE "T"\n\n'
            'ADD FIELD "code" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n\n'
            'ADD INDEX "Code" ON "T"\n  PRIMARY\n  INDEX-FIELD "code" ASCENDING\n'
        )
        target = base.replace('INITIAL ""\n', 'INITIAL ""\n  CASE-SENSITIVE\n')

        delta_df = self.assert_delta_reproduces_target(base, target)

        self.assertIn('DROP INDEX "Code" ON "T"', delta_df)
        self.assertIn('UPDATE FIELD "code" OF "T"\n  CASE-SENSITIVE', delta_df)
        self.assertIn('ADD INDEX "Code" ON "T"', delta_df)

    def test_multiline_and_quoted_values_are_written_correctly(self) -> None:
        base = (
            'ADD TABLE "T"\n  DESCRIPTION "old"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n'
        )
        target = (
            'ADD TABLE "T"\n  DESCRIPTION "line one\nline two"\n\n'
            'ADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n  VALEXP "a <> """""\n'
        )

        delta_df = self.assert_delta_reproduces_target(base, target)

        self.assertIn('UPDATE TABLE "T"\n  DESCRIPTION "line one\nline two"', delta_df)
        self.assertIn('VALEXP "a <> """""', delta_df)

    def test_detects_changes_that_the_regex_parser_missed(self) -> None:
        base = 'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  INITIAL ""\n  COLUMN-LABEL "A"\n'
        target = base.replace('"A"', '"Column A"')

        result = _compare_texts(base, target)
        field = result["tables"]["modified"][0]["fields"]["modified"][0]

        self.assertEqual({"from": "A", "to": "Column A"}, field["changes"]["column_label"])
        self.assertIn('UPDATE FIELD "a" OF "T"\n  COLUMN-LABEL "Column A"', result["delta_df"])

    def test_sports2020_round_trip(self) -> None:
        sports = (Path(__file__).parents[2] / "examples" / "sports2020.df").read_text(encoding="utf-8")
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

        delta_df = self.assert_delta_reproduces_target(definitions, target)

        self.assertIn('UPDATE FIELD "Phone" OF "BillTo"\n  FORMAT "x(30)"', delta_df)
        self.assertIn('ADD TABLE "Audit"', delta_df)
        self.assertIn("INCREMENT 10", delta_df)

    def test_rejects_invalid_rename_definitions_and_index_mode(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid rename definition"):
            _compare_texts('ADD TABLE "T"\n', 'ADD TABLE "T"\n', renames=["X,a,b"])
        with self.assertRaisesRegex(ValueError, "unique_index_mode"):
            _compare_texts('ADD TABLE "T"\n', 'ADD TABLE "T"\n', unique_index_mode="maybe")


if __name__ == "__main__":
    unittest.main()
