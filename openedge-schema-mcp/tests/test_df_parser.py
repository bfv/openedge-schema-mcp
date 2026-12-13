import unittest

from openedge_schema_mcp.df_parser import parse_df_document, quote, tokenize_records
from openedge_schema_mcp.schema import parse_df_contents


class TokenizerTests(unittest.TestCase):
    def test_doubled_quotes_unknown_values_and_multiline_strings(self) -> None:
        records = tokenize_records('  VALEXP "b <> """""\n  INITIAL ?\n  DESCRIPTION "one\ntwo"\n')

        self.assertEqual(["VALEXP", 'b <> ""'], [token.value for token in records[0][0]])
        self.assertIsNone(records[1][0][1].value)
        self.assertEqual("one\ntwo", records[2][0][1].value)
        self.assertEqual(3, len(records))

    def test_quote_doubles_quotes_and_writes_unknown(self) -> None:
        self.assertEqual('"Say ""hi"""', quote('Say "hi"'))
        self.assertEqual("?", quote(None))


class StatementTests(unittest.TestCase):
    def test_reads_statements_until_the_trailer(self) -> None:
        document = parse_df_document(
            '# a comment\nADD TABLE "T"\n  FROZEN\n\nADD FIELD "a" OF "T" AS character\n'
            "  NOT-CASE-SENSITIVE\n\n.\nPSC\ncpstream=ISO8859-1\n.\n0000000060\n"
        )

        self.assertEqual(["TABLE", "FIELD"], [statement.object_type for statement in document.statements])
        self.assertEqual("T", document.statements[1].owner)
        flag = document.statements[1].properties[1]
        self.assertEqual(("CASE-SENSITIVE", "no"), (flag.keyword, flag.value))
        self.assertEqual("ISO8859-1", document.trailer["cpstream"])

    def test_reads_index_flags_before_the_object_word(self) -> None:
        statement = parse_df_document('UPDATE PRIMARY INDEX "Key" ON "T"\n').statements[0]

        self.assertEqual(
            ("UPDATE", "INDEX", "Key", "T"), (statement.action, statement.object_type, statement.name, statement.owner)
        )
        self.assertEqual(["PRIMARY"], statement.flags)

    def test_reads_rename_target(self) -> None:
        statement = parse_df_document('RENAME INDEX "a" TO "b" ON "T"\n').statements[0]

        self.assertEqual(("a", "b", "T"), (statement.name, statement.new_name, statement.owner))


class SchemaModelTests(unittest.TestCase):
    def test_parses_quotes_labels_and_multiline_text_like_the_loader(self) -> None:
        schema = parse_df_contents(
            "demo",
            b'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  COLUMN-LABEL "Col"\n\n'
            b'ADD FIELD "b" OF "T" AS character\n  LABEL "Say ""hi"" now"\n  VALEXP "b <> """""\n'
            b'  DESCRIPTION "line one\nline two"\n  EXTENT 3\n  CASE-SENSITIVE\n',
            "demo.df",
        )
        first, second = schema.table("t").fields

        self.assertIsNone(first.label)
        self.assertEqual("Col", first.column_label)
        self.assertEqual('Say "hi" now', second.label)
        self.assertEqual('b <> ""', second.validation_expression)
        self.assertEqual("line one\nline two", second.description)
        self.assertEqual(3, second.extent)
        self.assertTrue(second.case_sensitive)

    def test_parses_index_components_and_triggers(self) -> None:
        schema = parse_df_contents(
            "demo",
            b'ADD TABLE "T"\n  TABLE-TRIGGER "CREATE" OVERRIDE PROCEDURE "t/create.p" CRC "123"\n\n'
            b'ADD FIELD "a" OF "T" AS character\n\nADD FIELD "b" OF "T" AS integer\n\n'
            b'ADD INDEX "Key" ON "T"\n  AREA "Index Area"\n  UNIQUE\n  PRIMARY\n'
            b'  INDEX-FIELD "a" ASCENDING ABBREVIATED\n  INDEX-FIELD "b" DESCENDING\n',
            "demo.df",
        )
        table = schema.table("T")
        index = table.indexes[0]

        self.assertEqual(["a", "b"], index.fields)
        self.assertTrue(index.components[0].abbreviated)
        self.assertFalse(index.components[1].ascending)
        self.assertEqual("Index Area", index.area)
        self.assertTrue(index.primary and index.unique and index.active)
        self.assertEqual("t/create.p", table.triggers[0].procedure)
        self.assertTrue(table.triggers[0].override)

    def test_applies_incremental_statements(self) -> None:
        schema = parse_df_contents(
            "demo",
            b'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n\nRENAME FIELD "a" OF "T" TO "b"\n\n'
            b'UPDATE FIELD "b" OF "T"\n  FORMAT "x(4)"\n\nRENAME TABLE "T" TO "U"\n',
            "demo.df",
        )

        field = schema.table("U").fields[0]
        self.assertEqual(("b", "x(4)", "U"), (field.name, field.format, field.table))


if __name__ == "__main__":
    unittest.main()
