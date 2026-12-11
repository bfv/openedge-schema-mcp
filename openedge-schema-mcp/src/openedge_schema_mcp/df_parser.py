"""Tokenize OpenEdge .df files the way the Data Dictionary loader reads them.

The rules follow ``prodict/dump/_lodsddl.p`` from the OpenEdge ADE sources:

* The loader reads the file with ``IMPORT``: one record per line, tokens are
  separated by blanks, a double-quoted string may span lines and a doubled
  quote inside it is a literal quote. An unquoted ``?`` is the unknown value.
* A record whose first token starts with ``#`` is a comment, and a record that
  is a single ``.`` ends the definitions; the ``PSC`` trailer follows it.
* A statement starts with an action word (``ADD``, ``UPDATE``, ``DROP``,
  ``RENAME`` and their synonyms), an object word and the object name, optionally
  followed by ``OF``/``ON`` and the owning table. Every other token pair is a
  ``KEYWORD value`` property. Some keywords are flags without a value, and a
  ``NOT-`` prefix negates a flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re


ACTIONS = {
    "ADD": "ADD",
    "CREATE": "ADD",
    "NEW": "ADD",
    "UPDATE": "UPDATE",
    "MODIFY": "UPDATE",
    "ALTER": "UPDATE",
    "CHANGE": "UPDATE",
    "DELETE": "DROP",
    "DROP": "DROP",
    "REMOVE": "DROP",
    "RENAME": "RENAME",
}

OBJECTS = {
    "DATABASE": "DATABASE",
    "CONNECT": "DATABASE",
    "FILE": "TABLE",
    "TABLE": "TABLE",
    "FIELD": "FIELD",
    "COLUMN": "FIELD",
    "INDEX": "INDEX",
    "KEY": "INDEX",
    "SEQUENCE": "SEQUENCE",
    "CONSTRAINT": "CONSTRAINT",
}

# Keywords that the loader treats as flags (no argument) per object type.
_FLAG_PATTERNS = {
    "TABLE": ("FROZEN", "HIDDEN"),
    "FIELD": ("MAND*", "NULL", "NULL-A*", "CASE-SENS*"),
    "INDEX": ("UNIQUE", "INACTIVE", "PRIMARY", "WORD"),
}

# Keywords whose argument is the rest of the record.
_REST_OF_RECORD = {
    "AREA",
    "TABLE-TRIGGER",
    "FILE-TRIGGER",
    "FIELD-TRIGGER",
    "INDEX-FIELD",
    "KEY-FIELD",
}


@dataclass(frozen=True)
class Token:
    """One token of an IMPORT record."""

    value: str | None
    quoted: bool
    text: str

    @property
    def word(self) -> str:
        """The token as an upper-case keyword ('' for quoted or unknown tokens)."""
        if self.quoted or self.value is None:
            return ""
        return self.value.upper()


@dataclass
class Property:
    """A keyword with its value, or with its argument tokens for multi-token keywords."""

    keyword: str
    value: str | None
    arguments: list[Token] = field(default_factory=list)
    negated: bool = False

    @property
    def text(self) -> str:
        return " ".join(token.text for token in self.arguments)


@dataclass
class Statement:
    """One .df statement such as ``ADD FIELD "Name" OF "Customer" AS character``."""

    action: str
    object_type: str
    name: str | None
    owner: str | None = None
    new_name: str | None = None
    flags: list[str] = field(default_factory=list)
    properties: list[Property] = field(default_factory=list)
    source: str = ""


@dataclass
class DfDocument:
    statements: list[Statement]
    trailer: dict[str, str]
    line_ending: str


def tokenize_records(text: str) -> list[tuple[list[Token], int, int]]:
    """Split text into IMPORT records with their source offsets."""
    records: list[tuple[list[Token], int, int]] = []
    tokens: list[Token] = []
    record_start = 0
    position = 0
    length = len(text)
    while position < length:
        character = text[position]
        if character == "\n":
            records.append((tokens, record_start, position))
            tokens = []
            position += 1
            record_start = position
            continue
        if character in " \t\r\f\v":
            position += 1
            continue
        if character == '"':
            token_start = position
            position += 1
            parts: list[str] = []
            while position < length:
                if text[position] == '"':
                    if position + 1 < length and text[position + 1] == '"':
                        parts.append('"')
                        position += 2
                        continue
                    position += 1
                    break
                parts.append(text[position])
                position += 1
            value = "".join(parts).replace("\r\n", "\n")
            tokens.append(Token(value, True, text[token_start:position]))
            continue
        token_start = position
        while position < length and text[position] not in ' \t\r\n\f\v"':
            position += 1
        raw = text[token_start:position]
        tokens.append(Token(None if raw == "?" else raw, False, raw))
    if tokens:
        records.append((tokens, record_start, length))
    return records


def parse_df_document(text: str) -> DfDocument:
    """Parse .df text into statements and the PSC trailer."""
    line_ending = "\r\n" if "\r\n" in text else "\n"
    records = tokenize_records(text)
    statements: list[Statement] = []
    current: Statement | None = None
    current_start = 0
    current_end = 0
    trailer: dict[str, str] = {}

    def finish() -> None:
        if current is not None:
            current.source = text[current_start:current_end].rstrip().replace("\r\n", "\n")
            statements.append(current)

    index = 0
    while index < len(records):
        tokens, start, end = records[index]
        index += 1
        if not tokens:
            continue
        first = tokens[0]
        if not first.quoted and first.value is not None and first.value.startswith("#"):
            continue
        if first.word == "." and len(tokens) == 1:
            finish()
            current = None
            trailer = _parse_trailer(records[index:])
            break
        if first.word in ACTIONS:
            finish()
            current = _start_statement(tokens)
            current_start, current_end = start, end
            continue
        if current is None:
            # Text before the first statement (for example a stray header) carries no definitions.
            continue
        _read_properties(current, tokens)
        current_end = end
    else:
        finish()
    return DfDocument(statements=statements, trailer=trailer, line_ending=line_ending)


def quote(value: str | None) -> str:
    """Quote a value the way the dump code does (``_dmputil.p`` dctquot)."""
    if value is None:
        return "?"
    return '"' + value.replace('"', '""') + '"'


def _parse_trailer(records: list[tuple[list[Token], int, int]]) -> dict[str, str]:
    trailer: dict[str, str] = {}
    for tokens, _, _ in records:
        if not tokens or tokens[0].value is None:
            continue
        entry = " ".join(token.value or "?" for token in tokens)
        if "=" in entry:
            key, _, value = entry.partition("=")
            trailer[key.strip().casefold()] = value.strip()
    return trailer


def _start_statement(tokens: list[Token]) -> Statement:
    action = ACTIONS[tokens[0].word]
    rest = tokens[1:]
    flags: list[str] = []
    object_type = OBJECTS.get(rest[0].word) if rest else None
    if object_type is None:
        # ADD [UNIQUE] [PRIMARY] [INACTIVE] INDEX name ...
        for position, token in enumerate(rest):
            if token.word in {"INDEX", "KEY"}:
                flags = [item.word for item in rest[:position]]
                rest = rest[position:]
                object_type = "INDEX"
                break
    if object_type is None:
        raise ValueError("Unknown .df object in statement: " + " ".join(token.text for token in tokens))

    name = rest[1].value if len(rest) > 1 else None
    statement = Statement(action=action, object_type=object_type, name=name, flags=flags)
    remaining = rest[2:]
    while remaining and remaining[0].word in {"OF", "ON"}:
        statement.owner = remaining[1].value if len(remaining) > 1 else None
        remaining = remaining[2:]
    _read_properties(statement, remaining)
    return statement


def _read_properties(statement: Statement, tokens: list[Token]) -> None:
    position = 0
    while position < len(tokens):
        token = tokens[position]
        keyword = token.word
        if not keyword:
            raise ValueError(
                f"Unexpected value {token.text} in {statement.action} {statement.object_type} {statement.name!r}"
            )
        if keyword in {"OF", "ON"}:
            statement.owner = tokens[position + 1].value if position + 1 < len(tokens) else None
            position += 2
            continue
        if keyword == "TO" and statement.action == "RENAME":
            statement.new_name = tokens[position + 1].value if position + 1 < len(tokens) else None
            position += 2
            continue
        if keyword in _REST_OF_RECORD:
            arguments = tokens[position + 1 :]
            value = arguments[0].value if arguments else None
            if keyword == "AREA" and arguments and not arguments[0].quoted:
                value = " ".join(argument.value or "" for argument in arguments)
            statement.properties.append(Property(keyword, value, list(arguments)))
            return
        negated = keyword.startswith("NOT-")
        if negated:
            keyword = keyword[4:]
        if keyword == "NO-ERROR" or _is_flag(statement.object_type, keyword):
            statement.properties.append(Property(keyword, "no" if negated else "yes", [], negated))
            position += 1
            continue
        argument = tokens[position + 1] if position + 1 < len(tokens) else None
        value = argument.value if argument is not None else None
        statement.properties.append(
            Property(keyword, value, [argument] if argument is not None else [], negated)
        )
        position += 2


def _is_flag(object_type: str, keyword: str) -> bool:
    for pattern in _FLAG_PATTERNS.get(object_type, ()):
        if pattern.endswith("*"):
            if keyword.startswith(pattern[:-1]):
                return True
        elif keyword == pattern:
            return True
    return False


def trailer_codepage(contents: bytes) -> bytes | None:
    """Return the cpstream value of the last trailer entry, if any."""
    matches = list(re.finditer(rb'(?i)cpstream\s*=\s*(?:"([^"\r\n]+)"|([^\s"\r\n]+))', contents))
    if not matches:
        return None
    return (matches[-1].group(1) or matches[-1].group(2)).strip()
