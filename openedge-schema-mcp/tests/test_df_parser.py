import pytest

from openedge_schema_mcp.df_parser import parse_df_document, quote, tokenize_records
from openedge_schema_mcp.schema import parse_df_contents

# --------------------------------------------------------------------------- tokenizer


def test_doubled_quotes_unknown_values_and_multiline_strings() -> None:
    records = tokenize_records('  VALEXP "b <> """""\n  INITIAL ?\n  DESCRIPTION "one\ntwo"\n')

    assert [token.value for token in records[0][0]] == ["VALEXP", 'b <> ""']
    assert records[1][0][1].value is None
    assert records[2][0][1].value == "one\ntwo"
    assert len(records) == 3


@pytest.mark.parametrize(("value", "expected"), [('Say "hi"', '"Say ""hi"""'), (None, "?")])
def test_quote_doubles_quotes_and_writes_unknown(value: str | None, expected: str) -> None:
    assert quote(value) == expected


# --------------------------------------------------------------------------- statements


def test_reads_statements_until_the_trailer() -> None:
    document = parse_df_document(
        '# a comment\nADD TABLE "T"\n  FROZEN\n\nADD FIELD "a" OF "T" AS character\n'
        "  NOT-CASE-SENSITIVE\n\n.\nPSC\ncpstream=ISO8859-1\n.\n0000000060\n"
    )

    assert [statement.object_type for statement in document.statements] == ["TABLE", "FIELD"]
    assert document.statements[1].owner == "T"
    flag = document.statements[1].properties[1]
    assert (flag.keyword, flag.value) == ("CASE-SENSITIVE", "no")
    assert document.trailer["cpstream"] == "ISO8859-1"


def test_reads_index_flags_before_the_object_word() -> None:
    statement = parse_df_document('UPDATE PRIMARY INDEX "Key" ON "T"\n').statements[0]

    assert (statement.action, statement.object_type, statement.name, statement.owner) == (
        "UPDATE",
        "INDEX",
        "Key",
        "T",
    )
    assert statement.flags == ["PRIMARY"]


def test_reads_rename_target() -> None:
    statement = parse_df_document('RENAME INDEX "a" TO "b" ON "T"\n').statements[0]

    assert (statement.name, statement.new_name, statement.owner) == ("a", "b", "T")


# --------------------------------------------------------------------------- schema model


def test_parses_quotes_labels_and_multiline_text_like_the_loader() -> None:
    schema = parse_df_contents(
        "demo",
        b'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n  FORMAT "x(8)"\n  COLUMN-LABEL "Col"\n\n'
        b'ADD FIELD "b" OF "T" AS character\n  LABEL "Say ""hi"" now"\n  VALEXP "b <> """""\n'
        b'  DESCRIPTION "line one\nline two"\n  EXTENT 3\n  CASE-SENSITIVE\n',
        "demo.df",
    )
    first, second = schema.table("t").fields

    assert first.label is None
    assert first.column_label == "Col"
    assert second.label == 'Say "hi" now'
    assert second.validation_expression == 'b <> ""'
    assert second.description == "line one\nline two"
    assert second.extent == 3
    assert second.case_sensitive


def test_parses_index_components_and_triggers() -> None:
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

    assert index.fields == ["a", "b"]
    assert index.components[0].abbreviated
    assert not index.components[1].ascending
    assert index.area == "Index Area"
    assert index.primary and index.unique and index.active
    assert table.triggers[0].procedure == "t/create.p"
    assert table.triggers[0].override


def test_applies_incremental_statements() -> None:
    schema = parse_df_contents(
        "demo",
        b'ADD TABLE "T"\n\nADD FIELD "a" OF "T" AS character\n\nRENAME FIELD "a" OF "T" TO "b"\n\n'
        b'UPDATE FIELD "b" OF "T"\n  FORMAT "x(4)"\n\nRENAME TABLE "T" TO "U"\n',
        "demo.df",
    )

    renamed = schema.table("U").fields[0]
    assert (renamed.name, renamed.format, renamed.table) == ("b", "x(4)", "U")


def test_field_rename_updates_indexes_that_spell_the_field_in_another_case() -> None:
    schema = parse_df_contents(
        "demo",
        b'ADD TABLE "T"\n\nADD FIELD "CustNum" OF "T" AS integer\n\n'
        b'ADD INDEX "Key" ON "T"\n  PRIMARY\n  INDEX-FIELD "custnum" ASCENDING\n\n'
        b'RENAME FIELD "CUSTNUM" OF "T" TO "CustomerNumber"\n',
        "demo.df",
    )
    table = schema.table("T")
    index = table.indexes[0]

    assert [item.name for item in table.fields] == ["CustomerNumber"]
    assert index.fields == ["CustomerNumber"]
    assert [component.name for component in index.components] == ["CustomerNumber"]


def test_renames_move_definition_and_unparsed_keys_to_the_new_name() -> None:
    schema = parse_df_contents(
        "demo",
        b'ADD TABLE "Old"\n  UNKNOWN-TABLE-KEYWORD 1\n\n'
        b'ADD FIELD "a" OF "Old" AS character\n  UNKNOWN-FIELD-KEYWORD 2\n\n'
        b'ADD INDEX "Key" ON "Old"\n  INDEX-FIELD "a" ASCENDING\n\nADD SEQUENCE "Seq"\n\n'
        b'RENAME TABLE "OLD" TO "New"\n\nRENAME FIELD "A" OF "New" TO "b"\n\n'
        b'RENAME INDEX "key" TO "Index" ON "New"\n\n'
        b'RENAME SEQUENCE "seq" TO "NextSeq"\n',
        "demo.df",
    )

    assert set(schema.definitions) == {
        ("table", "new"),
        ("field", "new", "b"),
        ("index", "new", "index"),
        ("sequence", "nextseq"),
    }
    assert schema.unparsed == {
        ("table", "new"): ["UNKNOWN-TABLE-KEYWORD 1"],
        ("field", "new", "b"): ["UNKNOWN-FIELD-KEYWORD 2"],
    }
    assert schema.find_table("NEW") is schema.table("new")
    assert schema.find_table("Old") is None
