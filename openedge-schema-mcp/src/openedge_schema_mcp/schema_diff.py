"""Compare exported OpenEdge schemas without connecting to a database.

Matching and the generated delta .df follow the OpenEdge incremental dump
(``prodict/dump/_dmpincr.p`` with ``_dmputil.p`` in the ADE sources):

* Tables, fields and sequences are matched by name (case-insensitively, as ABL
  compares names). An object that only exists in the base schema is dropped,
  unless a rename definition maps it to an object that only exists in the target.
* A field whose data type or extent changed cannot be updated in place: it is
  dropped (or first renamed out of the way when an index uses it) and added
  again. Only ``integer`` to ``int64`` is changed in place.
* Indexes are matched by their component lists, so an index with the same
  components but another name is renamed. Changed indexes are re-created; the
  old index is renamed to a temporary name first and dropped after the new
  index and the new primary index exist, because OpenEdge cannot drop the last
  or primary index of a table.
* New unique indexes on existing tables are created ``INACTIVE`` unless
  ``unique_index_mode`` is ``"active"`` (``DUMP_INC_INDEXMODE``); they then
  need ``proutil -C idxbuild``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
import re
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Literal

from .df_parser import quote
from .results import (
    AddedDetail,
    Change,
    Classification,
    DiffSource,
    DiffSummary,
    FieldDiff,
    FieldsDiff,
    IndexDiff,
    IndexesDiff,
    PrimaryOrUniqueIndexes,
    Rename,
    SchemaDiff,
    SequenceDiff,
    SequencesDiff,
    TableDiff,
    TablesDiff,
)
from .schema import (
    DatabaseSchema,
    Field,
    Index,
    IndexField,
    Sequence,
    Table,
    Trigger,
    parse_df,
    parse_df_contents,
)


_FIELD_ATTRIBUTES = (
    "data_type",
    "extent",
    "decimals",
    "length",
    "format",
    "format_sa",
    "initial",
    "initial_sa",
    "label",
    "label_sa",
    "column_label",
    "column_label_sa",
    "help_text",
    "help_sa",
    "validation_expression",
    "validation_message",
    "validation_message_sa",
    "view_as",
    "description",
    "can_read",
    "can_write",
    "mandatory",
    "case_sensitive",
    "max_width",
    "position",
    "order",
    "lob_area",
    "lob_bytes",
    "lob_size",
    "clob_codepage",
    "clob_collation",
    "clob_type",
    "triggers",
)
_TABLE_ATTRIBUTES = (
    "description",
    "dump_name",
    "label",
    "label_sa",
    "validation_expression",
    "validation_message",
    "validation_message_sa",
    "can_create",
    "can_read",
    "can_write",
    "can_delete",
    "can_dump",
    "can_load",
    "frozen",
    "hidden",
    "category",
    "area",
    "multitenant",
    "is_partitioned",
    "triggers",
)
_SEQUENCE_ATTRIBUTES = ("initial", "increment", "minimum", "maximum", "cycle_on_limit")
# Attributes the dump leaves out when they are unknown or blank; "" and ? are the same for them.
_BLANK_IS_UNKNOWN = {
    "description",
    "format_sa",
    "initial_sa",
    "label_sa",
    "column_label_sa",
    "help_text",
    "help_sa",
    "validation_expression",
    "validation_message",
    "validation_message_sa",
    "category",
}
_DEFAULT_INDEX_NAMES = {"default", "sql-default"}


UniqueIndexMode = Literal["inactive", "active"]


def compare_schema_files(
    base_schema_file: str,
    target_schema_file: str,
    project_directory: Path | str,
    *,
    database: str | None = None,
    include_delta_df: bool = False,
    renames: list[str] | None = None,
    unique_index_mode: UniqueIndexMode = "inactive",
    allow_outside_project: bool = False,
) -> SchemaDiff:
    """Compare two .df files; relative paths are resolved against ``project_directory``.

    Both files must be inside ``project_directory`` (after resolving symlinks and ``..``) unless
    ``allow_outside_project`` is set.
    """
    _validate_options(unique_index_mode)
    rename_definitions = parse_rename_definitions(renames or [])
    _validate_df_path(base_schema_file, "base_schema_file")
    _validate_df_path(target_schema_file, "target_schema_file")
    base_path = _project_path(project_directory, base_schema_file, "base_schema_file", allow_outside_project)
    target_path = _project_path(project_directory, target_schema_file, "target_schema_file", allow_outside_project)
    database_name = database or target_path.stem
    base = parse_df(database_name, base_path)
    target = parse_df(database_name, target_path)
    source: DiffSource = {"mode": "files", "base": str(base_path), "target": str(target_path)}
    return _compare(
        base,
        target,
        database_name=database_name,
        source=source,
        rename_definitions=rename_definitions,
        include_delta_df=include_delta_df,
        unique_index_mode=unique_index_mode,
    )


def compare_schema_refs(
    base_ref: str,
    target_ref: str,
    schema_file: str,
    project_directory: Path | str,
    *,
    database: str | None = None,
    include_delta_df: bool = False,
    renames: list[str] | None = None,
    unique_index_mode: UniqueIndexMode = "inactive",
) -> SchemaDiff:
    """Compare one .df file across two Git refs of the repository that contains ``project_directory``.

    ``schema_file`` is relative to ``project_directory``; blobs are read from Git, so the working
    tree is not changed.
    """
    _validate_options(unique_index_mode)
    rename_definitions = parse_rename_definitions(renames or [])
    for argument, ref in (("base_ref", base_ref), ("target_ref", target_ref)):
        if not ref.strip():
            raise ValueError(f"{argument} must not be empty.")
    relative_path = _project_relative_schema_path(schema_file)
    directory = Path(project_directory).resolve()
    repository_path = _git_project_prefix(directory) + relative_path
    base_contents = _git_schema_contents(directory, base_ref, repository_path)
    target_contents = _git_schema_contents(directory, target_ref, repository_path)
    database_name = database or Path(relative_path).stem
    base = parse_df_contents(database_name, base_contents, repository_path)
    target = parse_df_contents(database_name, target_contents, repository_path)
    source: DiffSource = {
        "mode": "git_refs",
        "base": f"{base_ref}:{repository_path}",
        "target": f"{target_ref}:{repository_path}",
    }
    return _compare(
        base,
        target,
        database_name=database_name,
        source=source,
        rename_definitions=rename_definitions,
        include_delta_df=include_delta_df,
        unique_index_mode=unique_index_mode,
    )


def _validate_options(unique_index_mode: str) -> None:
    if unique_index_mode not in {"active", "inactive"}:
        raise ValueError("unique_index_mode must be 'active' or 'inactive'.")


def _compare(
    base: DatabaseSchema,
    target: DatabaseSchema,
    *,
    database_name: str,
    source: DiffSource,
    rename_definitions: RenameDefinitions,
    include_delta_df: bool,
    unique_index_mode: str,
) -> SchemaDiff:
    plan = _IncrementalDump(base, target, rename_definitions, unique_index_mode == "inactive")
    delta_df = plan.render()
    result = _diff_result(plan, database_name, source)
    if include_delta_df:
        result["delta_df"] = delta_df
    return result


# --------------------------------------------------------------------------- renames


@dataclass
class RenameDefinitions:
    """Rename hints in the format of the incremental dump rename file (DUMP_INC_RENAMEFILE)."""

    tables: dict[str, str] = field(default_factory=dict)
    fields: dict[tuple[str, str], str] = field(default_factory=dict)
    sequences: dict[str, str] = field(default_factory=dict)


def parse_rename_definitions(lines: Iterable[str]) -> RenameDefinitions:
    """Parse ``T,old,new``, ``F,table,old,new`` and ``S,old,new`` entries.

    For a field, ``table`` is the table's name in the target schema.
    """
    definitions = RenameDefinitions()
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        entries = [entry.strip() for entry in line.split(",")]
        kind = entries[0].upper()
        if kind == "T" and len(entries) == 3:
            definitions.tables[entries[1].casefold()] = entries[2]
        elif kind == "F" and len(entries) == 4:
            definitions.fields[(entries[1].casefold(), entries[2].casefold())] = entries[3]
        elif kind == "S" and len(entries) == 3:
            definitions.sequences[entries[1].casefold()] = entries[2]
        else:
            raise ValueError(f"Invalid rename definition {raw_line!r}; use T,old,new or F,table,old,new or S,old,new.")
    return definitions


# --------------------------------------------------------------------------- incremental dump


@dataclass
class _FieldMatch:
    new_name: str
    old_name: str | None


@dataclass
class _IndexEntry:
    name: str
    components: str
    is_new: bool
    old_name: str | None = None


@dataclass
class _FieldChange:
    new: Field
    old: Field
    recreated: bool
    renamed: bool


@dataclass
class _IndexChange:
    name: str
    old_name: str | None
    new: Index | None
    old: Index | None
    kind: str  # added, removed, renamed, modified
    recreated: bool = False


@dataclass
class _TableChange:
    old: Table
    new: Table
    renamed: bool
    added_fields: list[Field] = field(default_factory=list)
    removed_fields: list[Field] = field(default_factory=list)
    changed_fields: list[_FieldChange] = field(default_factory=list)
    indexes: list[_IndexChange] = field(default_factory=list)
    primary_changed: bool = False


class _IncrementalDump:
    """Match two schemas and write the statements of an incremental .df."""

    def __init__(
        self,
        base: DatabaseSchema,
        target: DatabaseSchema,
        renames: RenameDefinitions,
        unique_indexes_inactive: bool,
    ) -> None:
        self.base = base
        self.target = target
        self.renames = renames
        self.unique_indexes_inactive = unique_indexes_inactive
        self.lines: list[str] = []
        self.warnings: list[str] = []
        self.added_tables: list[Table] = []
        self.removed_tables: list[Table] = []
        self.table_changes: list[_TableChange] = []
        self.added_sequences: list[Sequence] = []
        self.removed_sequences: list[Sequence] = []
        self.renamed_sequences: list[tuple[Sequence, Sequence]] = []
        self.changed_sequences: list[tuple[Sequence, Sequence]] = []
        self._temporary_number = 10000
        self._run()

    # -- output helpers -------------------------------------------------------

    def _block(self, header: str, properties: Iterable[str] = ()) -> None:
        self.lines.append(header)
        self.lines.extend(f"  {line}" for line in properties)
        self.lines.append("")

    def render(self) -> str:
        line_ending = self.target.line_ending
        body = "".join(line + line_ending for line in self.lines)
        body += "." + line_ending
        offset = len(body.encode("utf-8"))
        trailer = line_ending.join(["PSC", "cpstream=UTF-8", ".", f"{offset:010d}"]) + line_ending
        return body + trailer

    # -- main -----------------------------------------------------------------

    def _run(self) -> None:
        pairs = self._match_tables()
        for table in self.removed_tables:
            self.lines.append(f"DROP TABLE {quote(table.name)}")
        if self.removed_tables:
            self.lines.append("")
        renamed = [(old, new) for old, new in pairs if old.name.casefold() != new.name.casefold()]
        for old, new in renamed:
            self.lines.append(f"RENAME TABLE {quote(old.name)} TO {quote(new.name)}")
        if renamed:
            self.lines.append("")
        for table in self.added_tables:
            self._dump_new_table(table)
        for old, new in pairs:
            self._dump_table_changes(old, new)
        self._dump_sequences()

    def _match_tables(self) -> list[tuple[Table, Table]]:
        old_tables = sorted(self.base.tables.values(), key=lambda table: _sort_key(table.name))
        new_tables = sorted(self.target.tables.values(), key=lambda table: _sort_key(table.name))
        missing = [table for table in old_tables if self.target.find_table(table.name) is None]
        new_only = [table for table in new_tables if self.base.find_table(table.name) is None]
        matched_new: dict[str, Table] = {}
        for table in list(missing):
            target_name = self.renames.tables.get(table.name.casefold())
            candidate = next(
                (item for item in new_only if target_name and item.name.casefold() == target_name.casefold()),
                None,
            )
            if candidate is not None and candidate.name.casefold() not in matched_new:
                matched_new[candidate.name.casefold()] = table
                missing.remove(table)
        self.removed_tables = missing
        self.added_tables = [table for table in new_only if table.name.casefold() not in matched_new]
        pairs: list[tuple[Table, Table]] = []
        for table in new_tables:
            if table in self.added_tables:
                continue
            old = matched_new.get(table.name.casefold()) or self.base.table(table.name)
            pairs.append((old, table))
        return pairs

    # -- new tables -------------------------------------------------------------

    def _dump_new_table(self, table: Table) -> None:
        """Dump a new table completely, like ``_dmpdefs.p`` does."""
        self._source_block(("table", table.name))
        for item in _by_position(table.fields):
            self._source_block(("field", table.name, item.name))
        primary = [index for index in table.indexes if index.primary]
        others = sorted((index for index in table.indexes if not index.primary), key=lambda item: _sort_key(item.name))
        for index in primary + others:
            if index.name.casefold() == "sql-default":
                continue
            self._source_block(("index", table.name, index.name))

    def _source_block(self, key: tuple[str, ...]) -> None:
        definition = self.target.definitions[tuple([key[0], *(name.casefold() for name in key[1:])])]
        self.lines.extend(definition.split("\n"))
        self.lines.append("")

    # -- altered tables ---------------------------------------------------------

    def _dump_table_changes(self, old: Table, new: Table) -> None:
        change = _TableChange(old=old, new=new, renamed=old.name.casefold() != new.name.casefold())
        self.table_changes.append(change)
        self._dump_table_properties(old, new)
        if old.area is not None and new.area is not None and old.area != new.area:
            self.warnings.append(
                f'The AREA of table "{new.name}" changed from "{old.area}" to "{new.area}". The incremental '
                'dump cannot change areas: use "proutil tablemove".'
            )
        if old.multitenant != new.multitenant or old.is_partitioned != new.is_partitioned:
            self.warnings.append(
                f'The multi-tenant or partitioning setting of table "{new.name}" changed; '
                "the delta .df does not contain this change."
            )

        field_list, missing, critical = self._match_fields(change)
        renamed_in_place = self._dump_field_renames(old, new, field_list)

        dropped: list[tuple[str, str]] = []
        readd_indexes: list[Index] = []
        for match in field_list:
            new_field = new.find_field(match.new_name)
            assert new_field is not None
            old_field = old.find_field(match.old_name) if match.old_name is not None else None
            current_name = (
                match.new_name
                if old_field is not None and old_field.name.casefold() in renamed_in_place
                else old_field.name
                if old_field is not None
                else match.new_name
            )
            to_int64 = False
            recreate = False
            if old_field is not None:
                to_int64 = _is_int64_widening(old_field, new_field)
                recreate = _is_critical(old_field, new_field)
            renamed = match.old_name is not None and match.old_name.casefold() != match.new_name.casefold()
            if old_field is not None and recreate:
                change.changed_fields.append(_FieldChange(new_field, old_field, True, renamed))
                if any(_index_uses(index, old_field.name) for index in old.indexes):
                    temporary = self._temporary_field_name(old_field.name, old, new, missing)
                    self._block(f"RENAME FIELD {quote(current_name)} OF {quote(new.name)} TO {quote(temporary)}")
                    missing.append(temporary)
                else:
                    dropped.append((new_field.name, old_field.name))
                    self._block(f"DROP FIELD {quote(current_name)} OF {quote(new.name)}")
                old_field = None
            if old_field is not None and old_field.case_sensitive != new_field.case_sensitive:
                index = next((item for item in old.indexes if _index_uses(item, old_field.name)), None)
                if index is not None and new.find_index(index.name) is not None:
                    self._block(f"DROP INDEX {quote(index.name)} ON {quote(new.name)}")
                    readd_indexes.append(index)
            if old_field is None:
                if not any(item.new is new_field for item in change.changed_fields):
                    change.added_fields.append(new_field)
                self._block(
                    f"ADD FIELD {quote(new_field.name)} OF {quote(new.name)} AS {new_field.data_type}",
                    self._field_properties(None, new_field, new),
                )
                continue
            properties = self._field_properties(old_field, new_field, new)
            if properties or to_int64:
                header = f"UPDATE FIELD {quote(new_field.name)} OF {quote(new.name)}"
                if to_int64:
                    header += f" AS {new_field.data_type}"
                self._block(header, properties)
            if properties or to_int64 or renamed:
                change.changed_fields.append(_FieldChange(new_field, old_field, False, renamed))

        for index in readd_indexes:
            self._block(f"ADD INDEX {quote(index.name)} ON {quote(new.name)}", _index_properties(index, index.active))
            if index.primary:
                self._block(f"UPDATE PRIMARY INDEX {quote(index.name)} ON {quote(new.name)}")

        self._dump_indexes(change, field_list, dropped, critical)
        self._dump_field_drops(change, missing)

    def _dump_field_renames(self, old: Table, new: Table, field_list: list[_FieldMatch]) -> set[str]:
        """Write the RENAME FIELD statements; return the casefolded old names that were renamed in place."""
        renamed_in_place: set[str] = set()
        for match in field_list:
            if match.old_name is None or match.old_name.casefold() == match.new_name.casefold():
                continue
            new_field = new.find_field(match.new_name)
            same_name_old = old.find_field(match.new_name)
            if same_name_old is not None and new_field is not None and _is_critical(same_name_old, new_field):
                continue
            self.lines.append(f"RENAME FIELD {quote(match.old_name)} OF {quote(new.name)} TO {quote(match.new_name)}")
            renamed_in_place.add(match.old_name.casefold())
        if renamed_in_place:
            self.lines.append("")
        return renamed_in_place

    def _dump_field_drops(self, change: _TableChange, names: list[str]) -> None:
        """Drop the fields that are missing from the target, after the indexes that used them are gone."""
        for name in names:
            self.lines.append(f"DROP FIELD {quote(name)} OF {quote(change.new.name)}")
            removed = change.old.find_field(name)
            if removed is not None:
                change.removed_fields.append(removed)
        if names:
            self.lines.append("")

    def _dump_table_properties(self, old: Table, new: Table) -> None:
        properties: list[str] = []
        for attribute, keyword, ignore_case in (
            ("can_read", "CAN-READ", False),
            ("can_write", "CAN-WRITE", False),
            ("can_create", "CAN-CREATE", False),
            ("can_delete", "CAN-DELETE", False),
            ("can_dump", "CAN-DUMP", False),
            ("can_load", "CAN-LOAD", False),
            ("description", "DESCRIPTION", True),
            ("label", "LABEL", False),
            ("label_sa", "LABEL-SA", False),
            ("validation_expression", "VALEXP", False),
            ("validation_message", "VALMSG", True),
            ("validation_message_sa", "VALMSG-SA", False),
            ("dump_name", "DUMP-NAME", False),
            ("category", "CATEGORY", False),
            ("file_misc26", "FILE-MISC26", False),
        ):
            if not _same(attribute, getattr(old, attribute), getattr(new, attribute), ignore_case):
                properties.append(f"{keyword} {quote(getattr(new, attribute))}")
        if old.hidden != new.hidden:
            properties.append("HIDDEN" if new.hidden else "NOT-HIDDEN")
        if new.frozen and not old.frozen:
            properties.append("FROZEN")
        triggers = _trigger_changes("TABLE-TRIGGER", old.triggers, new.triggers)
        if properties:
            self._block(f"UPDATE TABLE {quote(new.name)}", properties)
        if triggers:
            self._block(f"UPDATE TABLE {quote(new.name)}", triggers)

    def _match_fields(self, change: _TableChange) -> tuple[list[_FieldMatch], list[str], list[str]]:
        old, new = change.old, change.new
        missing: list[tuple[str, bool]] = []
        for old_field in _by_position(old.fields):
            new_field = new.find_field(old_field.name)
            if new_field is None:
                missing.append((old_field.name, False))
            elif _is_critical(old_field, new_field):
                missing.append((old_field.name, True))
        field_list = [
            _FieldMatch(item.name, item.name if old.find_field(item.name) is not None else None)
            for item in _by_position(new.fields)
        ]
        new_only = {match.new_name.casefold() for match in field_list if match.old_name is None}
        remaining: list[str] = []
        critical: list[str] = []
        for name, is_critical in missing:
            target = self.renames.fields.get((new.name.casefold(), name.casefold()))
            if target is not None and target.casefold() in new_only:
                match = next(
                    (
                        item
                        for item in field_list
                        if item.new_name.casefold() == target.casefold() and item.old_name is None
                    ),
                    None,
                )
                if match is not None:
                    match.old_name = name
                    if is_critical:
                        original = next(item for item in field_list if item.new_name.casefold() == name.casefold())
                        original.old_name = None
                continue
            if is_critical:
                critical.append(name)
                continue
            remaining.append(name)
        return field_list, remaining, critical

    def _field_properties(self, old: Field | None, new: Field, table: Table) -> list[str]:
        """The property lines of an ADD FIELD (old is None) or UPDATE FIELD statement."""
        lines: list[str] = []
        adding = old is None

        def text(
            attribute: str, keyword: str, skip_when_adding: str = "blank", ignore_case: bool = False, sa: bool = False
        ) -> None:
            value = getattr(new, attribute)
            if adding:
                if skip_when_adding == "blank" and (value is None or value == ""):
                    return
                if skip_when_adding == "unknown" and value is None:
                    return
                if skip_when_adding == "star" and value == "*":
                    return
                lines.append(f"{keyword} {quote(value)}")
                return
            previous = getattr(old, attribute)
            if sa and {value, previous} <= {None, ""}:
                return
            if not _same(attribute, previous, value, ignore_case):
                lines.append(f"{keyword} {quote(value)}")

        def number(attribute: str, keyword: str, skip_when_adding: object = None) -> None:
            value = getattr(new, attribute)
            if adding:
                if value is None or value == skip_when_adding:
                    return
            elif value == getattr(old, attribute):
                return
            lines.append(f"{keyword} {'?' if value is None else value}")

        text("description", "DESCRIPTION")
        text("format", "FORMAT", skip_when_adding="never")
        text("format_sa", "FORMAT-SA", sa=True)
        number("position", "POSITION")
        text("initial", "INITIAL", skip_when_adding="never")
        text("initial_sa", "INITIAL-SA", sa=True)
        text("help_text", "HELP")
        text("help_sa", "HELP-SA")
        text("label", "LABEL", skip_when_adding="unknown")
        text("label_sa", "LABEL-SA", sa=True)
        text("column_label", "COLUMN-LABEL", skip_when_adding="unknown")
        text("column_label_sa", "COLUMN-LABEL-SA", sa=True)
        text("can_read", "CAN-READ", skip_when_adding="star")
        text("can_write", "CAN-WRITE", skip_when_adding="star")
        text("validation_expression", "VALEXP")
        text("validation_message", "VALMSG", ignore_case=True)
        text("validation_message_sa", "VALMSG-SA")
        text("view_as", "VIEW-AS", skip_when_adding="unknown")
        number("extent", "EXTENT", skip_when_adding=0)
        if new.data_type.casefold() in {"decimal", "dec"}:
            number("decimals", "DECIMALS")
        else:
            number("length", "LENGTH")
        number("order", "ORDER")
        if old is None:
            if new.mandatory:
                lines.append("MANDATORY")
            if new.case_sensitive:
                lines.append("CASE-SENSITIVE")
        else:
            if new.mandatory != old.mandatory:
                lines.append("MANDATORY" if new.mandatory else "NULL-ALLOWED")
            if new.case_sensitive != old.case_sensitive:
                lines.append("CASE-SENSITIVE" if new.case_sensitive else "NOT-CASE-SENSITIVE")
        if new.data_type.casefold() in {"blob", "clob"}:
            if old is None:
                if new.lob_area is not None:
                    lines.append(f"LOB-AREA {quote(new.lob_area)}")
                number("lob_bytes", "LOB-BYTES")
                if new.lob_size is not None:
                    lines.append(f"LOB-SIZE {new.lob_size}")
                if new.data_type.casefold() == "clob":
                    for attribute, keyword in (
                        ("clob_codepage", "CLOB-CODEPAGE"),
                        ("clob_collation", "CLOB-COLLATION"),
                    ):
                        if getattr(new, attribute) is not None:
                            lines.append(f"{keyword} {quote(getattr(new, attribute))}")
                    number("clob_type", "CLOB-TYPE")
            else:
                number("lob_bytes", "LOB-BYTES")
                if new.lob_size != old.lob_size:
                    lines.append(f"LOB-SIZE {new.lob_size if new.lob_size is not None else '?'}")
                if new.data_type.casefold() == "clob" and new.clob_type != old.clob_type:
                    lines.append(f"CLOB-TYPE {new.clob_type if new.clob_type is not None else '?'}")
                    if new.clob_type == 1 and old.clob_type == 2:
                        self.warnings.append(
                            f'CLOB-TYPE of "{table.name}.{new.name}" changes from 2 to 1; this only loads when '
                            "the column codepage equals the database codepage."
                        )
                if new.lob_area != old.lob_area:
                    self.warnings.append(
                        f'LOB field "{table.name}.{new.name}" is in area "{new.lob_area}" in the target but '
                        f'in "{old.lob_area}" in the base; the delta .df does not move LOB data.'
                    )
        else:
            number("max_width", "MAX-WIDTH")
        lines.extend(_trigger_changes("FIELD-TRIGGER", old.triggers if old else [], new.triggers))
        if adding:
            lines.extend(self.target.unparsed.get(("field", table.name.casefold(), new.name.casefold()), []))
        return lines

    def _temporary_field_name(self, name: str, old: Table, new: Table, missing: list[str]) -> str:
        taken = {item.name.casefold() for item in old.fields} | {item.name.casefold() for item in new.fields}
        taken |= {item.casefold() for item in missing}
        for number in range(1, 100):
            candidate = f"Z_{name[:28]}{number:02d}"
            if candidate.casefold() not in taken:
                return candidate
        raise ValueError(f'Could not find a temporary name for field "{name}".')

    # -- indexes ----------------------------------------------------------------

    def _dump_indexes(
        self,
        change: _TableChange,
        field_list: list[_FieldMatch],
        dropped: list[tuple[str, str]],
        critical: list[str],
    ) -> None:
        old, new = change.old, change.new
        old_names = {match.old_name.casefold(): match.old_name for match in field_list if match.old_name}
        new_to_old = {match.new_name.casefold(): match.old_name for match in field_list}
        dropped_names = {name.casefold() for pair in dropped for name in pair}

        old_entries: list[_IndexEntry] = []
        primary_old = ""
        for index in old.indexes:
            if index.name.casefold() in _DEFAULT_INDEX_NAMES:
                continue
            components = _index_components(index, old, lambda name: old_names.get(name.casefold(), "*"))
            old_entries.append(_IndexEntry(index.name, components, False))
            if index.primary:
                primary_old = components
        new_entries: list[_IndexEntry] = []
        primary_new = ""
        for index in new.indexes:
            if index.name.casefold() in _DEFAULT_INDEX_NAMES:
                continue
            components = _index_components(index, new, lambda name: new_to_old.get(name.casefold()) or name)
            new_entries.append(_IndexEntry(index.name, components, True))
            if index.primary:
                primary_new = components

        temporary_drops: list[str] = []
        original_names: dict[str, str] = {}
        for entry in new_entries:
            alternative = next((item for item in old_entries if item.name.casefold() == entry.name.casefold()), None)
            if alternative is None or alternative.components == entry.components:
                continue
            if _only_int64_widening(alternative.components, entry.components):
                if primary_new == entry.components and primary_old == alternative.components:
                    primary_new = primary_old
                old_entries.remove(alternative)
                entry.old_name = alternative.name
                continue
            temporary = self._resolve_index_conflict(entry.name, old_entries, new.name, original_names)
            if temporary:
                temporary_drops.append(temporary)

        # Unchanged or renamed: same component list.
        for entry in new_entries:
            if entry.old_name is not None:
                continue
            alternative = next((item for item in old_entries if item.components == entry.components), None)
            if alternative is None:
                continue
            entry.old_name = original_names.get(alternative.name, alternative.name)
            entry_current = alternative.name
            old_entries.remove(alternative)
            if entry_current in temporary_drops:
                # Renamed out of the way earlier but still needed: it is renamed again, not dropped.
                temporary_drops.remove(entry_current)
            new_index = new.find_index(entry.name)
            old_index = old.find_index(entry.old_name)
            assert new_index is not None and old_index is not None
            if old_index.area is not None and new_index.area is not None and old_index.area != new_index.area:
                self.warnings.append(
                    f'Index "{new.name}.{new_index.name}" is in area "{new_index.area}" in the target but in '
                    f'"{old_index.area}" in the base. The incremental dump cannot change areas: '
                    'use "proutil idxmove".'
                )
            if entry_current.casefold() != entry.name.casefold():
                self._resolve_index_conflict(entry.name, old_entries, new.name, original_names)
                self._block(f"RENAME INDEX {quote(entry_current)} TO {quote(entry.name)} ON {quote(new.name)}")
                change.indexes.append(_IndexChange(entry.name, entry.old_name, new_index, old_index, "renamed"))
            self._index_state_update(old_index, new_index, new.name, change)

        # New indexes.
        added = [entry for entry in new_entries if entry.old_name is None]
        activate_unique = not self.unique_indexes_inactive
        if not activate_unique and any(
            (index.unique and index.active and not index.primary)
            for index in (new.find_index(entry.name) for entry in added)
            if index is not None
        ):
            self.warnings.append(
                f'Table "{new.name}": new unique indexes are created INACTIVE. Run "proutil -C idxbuild" '
                "after loading the .df to activate them."
            )
        for entry in added:
            added_index = new.find_index(entry.name)
            assert added_index is not None
            if not any(component.casefold() in dropped_names for component in added_index.fields):
                self._resolve_index_conflict(entry.name, old_entries, new.name, original_names)
            # A new primary index is kept active: OpenEdge cannot make an inactive index primary.
            active = added_index.active and (activate_unique or not added_index.unique or added_index.primary)
            self._block(
                f"ADD INDEX {quote(added_index.name)} ON {quote(new.name)}", _index_properties(added_index, active)
            )
            previous = old.find_index(entry.name)
            change.indexes.append(
                _IndexChange(
                    entry.name,
                    None,
                    added_index,
                    previous,
                    "modified" if previous is not None else "added",
                    recreated=previous is not None,
                )
            )

        new_primary = new.primary_index
        if new_primary is not None and primary_new != primary_old:
            self._block(f"UPDATE PRIMARY INDEX {quote(new_primary.name)} ON {quote(new.name)}")
            change.primary_changed = True

        dropped_any = False
        for entry in old_entries:
            if entry.name in temporary_drops:
                temporary_drops.remove(entry.name)
            original = original_names.get(entry.name, entry.name)
            old_index = old.find_index(original)
            if old_index is not None and any(component.casefold() in dropped_names for component in old_index.fields):
                continue
            if not any(item.name == original and item.kind == "modified" for item in change.indexes):
                change.indexes.append(_IndexChange(original, original, None, old_index, "removed"))
            self.lines.append(f"DROP INDEX {quote(entry.name)} ON {quote(new.name)}")
            dropped_any = True
        if dropped_any:
            self.lines.append("")
        for temporary in temporary_drops:
            self.lines.append(f"DROP INDEX {quote(temporary)} ON {quote(new.name)}")
        if temporary_drops:
            self.lines.append("")

    def _index_state_update(self, old: Index, new: Index, table_name: str, change: _TableChange) -> None:
        description_changed = (old.description or "") != (new.description or "")
        if not new.active and old.active:
            self.lines.append(f"UPDATE INACTIVE INDEX {quote(new.name)} OF {quote(table_name)}")
            if description_changed:
                self.lines.append(f"  DESCRIPTION {quote(new.description)}")
            self.lines.append("")
        elif description_changed:
            self._block(
                f"UPDATE INDEX {quote(new.name)} OF {quote(table_name)}", [f"DESCRIPTION {quote(new.description)}"]
            )
        if ((not new.active and old.active) or description_changed) and not any(
            item.name == new.name for item in change.indexes
        ):
            change.indexes.append(_IndexChange(new.name, old.name, new, old, "modified"))

    def _resolve_index_conflict(
        self, name: str, old_entries: list[_IndexEntry], table_name: str, original_names: dict[str, str]
    ) -> str | None:
        """Rename an index that is about to be dropped when its name is needed (Check_Index_Conflict)."""
        conflicting = next((item for item in old_entries if item.name.casefold() == name.casefold()), None)
        if conflicting is None:
            return None
        self._temporary_number += 1
        temporary = f"temp-{self._temporary_number}"
        self._block(f"RENAME INDEX {quote(conflicting.name)} TO {quote(temporary)} ON {quote(table_name)}")
        original_names[temporary] = original_names.get(conflicting.name, conflicting.name)
        conflicting.name = temporary
        return temporary

    # -- sequences ----------------------------------------------------------------

    def _dump_sequences(self) -> None:
        old_sequences = [item for item in self.base.sequences if not item.name.startswith("$")]
        new_sequences = [item for item in self.target.sequences if not item.name.startswith("$")]
        missing = [item for item in old_sequences if self.target.sequence(item.name) is None]
        new_only = {item.name.casefold(): item for item in new_sequences if self.base.sequence(item.name) is None}
        renamed_to: dict[str, Sequence] = {}
        for sequence in list(missing):
            target_name = self.renames.sequences.get(sequence.name.casefold())
            if target_name and target_name.casefold() in new_only and target_name.casefold() not in renamed_to:
                renamed_to[target_name.casefold()] = sequence
                missing.remove(sequence)
        self.removed_sequences = missing
        for sequence in missing:
            self.lines.append(f"DROP SEQUENCE {quote(sequence.name)}")
        if missing:
            self.lines.append("")
        for new_name, sequence in renamed_to.items():
            self.lines.append(f"RENAME SEQUENCE {quote(sequence.name)} TO {quote(new_only[new_name].name)}")
            self.renamed_sequences.append((sequence, new_only[new_name]))
        if renamed_to:
            self.lines.append("")
        for sequence in new_sequences:
            previous = renamed_to.get(sequence.name.casefold()) or self.base.sequence(sequence.name)
            if previous is None:
                self.added_sequences.append(sequence)
                lines = []
                if sequence.multitenant:
                    lines.append("MULTITENANT yes")
                lines.extend(
                    [
                        f"INITIAL {_value(sequence.initial)}",
                        f"INCREMENT {_value(sequence.increment)}",
                        f"CYCLE-ON-LIMIT {'yes' if sequence.cycle_on_limit else 'no'}",
                    ]
                )
                if sequence.minimum is not None:
                    lines.append(f"MIN-VAL {sequence.minimum}")
                if sequence.maximum is not None:
                    lines.append(f"MAX-VAL {sequence.maximum}")
                self._block(f"ADD SEQUENCE {quote(sequence.name)}", lines)
                continue
            if previous.multitenant != sequence.multitenant:
                self.warnings.append(
                    f'The multi-tenant setting of sequence "{sequence.name}" differs; it is not changed.'
                )
            lines = []
            if previous.initial != sequence.initial:
                lines.append(f"INITIAL {_value(sequence.initial)}")
            if previous.increment != sequence.increment:
                lines.append(f"INCREMENT {_value(sequence.increment)}")
            if previous.cycle_on_limit != sequence.cycle_on_limit:
                lines.append(f"CYCLE-ON-LIMIT {'yes' if sequence.cycle_on_limit else 'no'}")
            if previous.minimum != sequence.minimum:
                lines.append(f"MIN-VAL {_value(sequence.minimum)}")
            if previous.maximum != sequence.maximum:
                lines.append(f"MAX-VAL {_value(sequence.maximum)}")
            if lines:
                self._block(f"UPDATE SEQUENCE {quote(sequence.name)}", lines)
                self.changed_sequences.append((previous, sequence))


# --------------------------------------------------------------------------- helpers


def _by_position(fields: list[Field]) -> list[Field]:
    return [
        item
        for _, item in sorted(
            enumerate(fields),
            key=lambda pair: (pair[1].position if pair[1].position is not None else 10**9, pair[0]),
        )
    ]


def _is_int64_widening(old: Field, new: Field) -> bool:
    return old.data_type.casefold() in {"integer", "int"} and new.data_type.casefold() == "int64"


def _is_critical(old: Field, new: Field) -> bool:
    """A change that requires the field to be dropped and added again."""
    if old.extent != new.extent:
        return True
    if old.data_type.casefold() != new.data_type.casefold():
        return not _is_int64_widening(old, new)
    if new.data_type.casefold() == "clob":
        return old.clob_codepage != new.clob_codepage or old.clob_collation != new.clob_collation
    return False


def _index_uses(index: Index, field_name: str) -> bool:
    return any(component.casefold() == field_name.casefold() for component in index.fields)


def _index_components(index: Index, table: Table, field_name: Callable[[str], str]) -> str:
    """The component signature used to match indexes (unique/word flags, types, order, fields)."""
    parts = [("u" if index.unique else "a") + ("w" if index.word else "f")]
    for component in index.components:
        definition = table.find_field(component.name)
        data_type = definition.data_type.casefold() if definition is not None else "?"
        parts.append(data_type)
        parts.append(
            ("+" if component.ascending else "-") + ("y" if component.abbreviated else "n") + field_name(component.name)
        )
    return ",".join(parts)


def _only_int64_widening(old: str, new: str) -> bool:
    old_parts = old.split(",")
    new_parts = new.split(",")
    if len(old_parts) != len(new_parts) or old_parts[0] != new_parts[0]:
        return False
    widened = 0
    for position in range(1, len(old_parts), 2):
        if old_parts[position + 1] != new_parts[position + 1]:
            return False
        if old_parts[position] != new_parts[position]:
            if old_parts[position] in {"integer", "int"} and new_parts[position] == "int64":
                widened += 1
            else:
                return False
    return widened > 0


def _index_properties(index: Index, active: bool) -> list[str]:
    lines: list[str] = []
    if index.area is not None:
        lines.append(f"AREA {quote(index.area)}")
    if index.unique:
        lines.append("UNIQUE")
    if not active:
        lines.append("INACTIVE")
    if index.word:
        lines.append("WORD")
    if index.description:
        lines.append(f"DESCRIPTION {quote(index.description)}")
    for component in index.components:
        line = f"INDEX-FIELD {quote(component.name)} {'ASCENDING' if component.ascending else 'DESCENDING'}"
        if component.abbreviated:
            line += " ABBREVIATED"
        if component.unsorted:
            line += " UNSORTED"
        lines.append(line)
    return lines


def _trigger_changes(keyword: str, old: list[Trigger], new: list[Trigger]) -> list[str]:
    lines: list[str] = []
    for trigger in sorted(old, key=lambda item: item.event):
        if not any(item.event == trigger.event for item in new):
            lines.append(f"{keyword} {quote(trigger.event)} DELETE")
    for trigger in sorted(new, key=lambda item: item.event):
        previous = next((item for item in old if item.event == trigger.event), None)
        if previous == trigger:
            continue
        lines.append(
            f"{keyword} {quote(trigger.event)} {'OVERRIDE' if trigger.override else 'NO-OVERRIDE'} "
            f"PROCEDURE {quote(trigger.procedure)} CRC {quote(trigger.crc if trigger.crc is not None else '?')}"
        )
    return lines


def _same(attribute: str, old: object, new: object, ignore_case: bool = False) -> bool:
    if attribute in _BLANK_IS_UNKNOWN:
        old = old or None
        new = new or None
    if ignore_case and isinstance(old, str) and isinstance(new, str):
        return old.casefold() == new.casefold()
    return old == new


def _value(value: str | None) -> str:
    return "?" if value is None else value


def _sort_key(name: str) -> tuple[str, str]:
    return name.casefold(), name


# --------------------------------------------------------------------------- JSON result


def _diff_result(plan: _IncrementalDump, database: str, source: DiffSource) -> SchemaDiff:
    summary: DiffSummary = {"additive_changes": 0, "potential_data_migrations": 0, "breaking_changes": 0}

    def count(classification: Classification) -> None:
        if classification == "additive":
            summary["additive_changes"] += 1
        elif classification == "potential_data_migration":
            summary["potential_data_migrations"] += 1
        else:
            summary["breaking_changes"] += 1

    for _ in plan.added_tables:
        count("additive")
    for _ in plan.removed_tables:
        count("breaking")
    modified_tables: list[TableDiff] = []
    renamed_tables: list[Rename] = []
    for change in plan.table_changes:
        if change.renamed:
            renamed_tables.append({"from": change.old.name, "to": change.new.name})
            count("breaking")
        entry = _table_change_result(change, count)
        if entry is not None:
            modified_tables.append(entry)

    for _ in plan.added_sequences:
        count("additive")
    for _ in plan.removed_sequences:
        count("breaking")
    for _ in plan.renamed_sequences:
        count("breaking")
    sequence_changes: list[SequenceDiff] = []
    for old, new in plan.changed_sequences:
        sequence_changes.append(
            {
                "name": new.name,
                "changes": _attribute_changes(old, new, _SEQUENCE_ATTRIBUTES),
                "classification": "potential_data_migration",
                "reason": "Changing sequence settings can alter generated values.",
            }
        )
        count("potential_data_migration")

    # Only the non-empty change lists of a section are returned, so unchanged parts add no output.
    tables: TablesDiff = {}
    if plan.added_tables:
        tables["added"] = [table.name for table in plan.added_tables]
    if plan.removed_tables:
        tables["removed"] = [table.name for table in plan.removed_tables]
    if renamed_tables:
        tables["renamed"] = renamed_tables
    if modified_tables:
        tables["modified"] = modified_tables
    if plan.added_tables:
        tables["added_classification"] = "additive"
    if plan.removed_tables:
        tables["removed_classification"] = "breaking"
        tables["removed_reason"] = "Removing a table can break consumers of its schema and discards its data."
    if renamed_tables:
        tables["renamed_classification"] = "breaking"
        tables["renamed_reason"] = "Renaming a table keeps its data but breaks code that uses the old name."
    sequences: SequencesDiff = {}
    if plan.added_sequences:
        sequences["added"] = [item.name for item in plan.added_sequences]
    if plan.removed_sequences:
        sequences["removed"] = [item.name for item in plan.removed_sequences]
    if plan.renamed_sequences:
        sequences["renamed"] = [{"from": old.name, "to": new.name} for old, new in plan.renamed_sequences]
    if sequence_changes:
        sequences["modified"] = sequence_changes
    if plan.added_sequences:
        sequences["added_classification"] = "additive"
    if plan.removed_sequences:
        sequences["removed_classification"] = "breaking"
        sequences["removed_reason"] = "Removing a sequence can break code that requests its values."
    result: SchemaDiff = {
        "database": database,
        "source": source,
        "tables": tables,
        "sequences": sequences,
        "summary": summary,
    }
    if plan.warnings:
        result["warnings"] = plan.warnings
    return result


_Count = Callable[[Classification], None]


def _table_change_result(change: _TableChange, count: _Count) -> TableDiff | None:
    added_fields = sorted(change.added_fields, key=lambda item: _sort_key(item.name))
    removed_fields = sorted(change.removed_fields, key=lambda item: _sort_key(item.name))
    for item in added_fields:
        count("potential_data_migration" if item.mandatory else "additive")
    for _ in removed_fields:
        count("breaking")

    modified_fields: list[FieldDiff] = []
    renamed_fields: list[Rename] = []
    for field_change in sorted(change.changed_fields, key=lambda item: _sort_key(item.new.name)):
        if field_change.renamed:
            renamed_fields.append({"from": field_change.old.name, "to": field_change.new.name})
            count("breaking")
        changes = _attribute_changes(field_change.old, field_change.new, _FIELD_ATTRIBUTES)
        if not changes:
            continue
        classification, reason = _classify_field(field_change, changes)
        count(classification)
        entry: FieldDiff = {
            "name": field_change.new.name,
            "changes": changes,
            "classification": classification,
            "reason": reason,
        }
        if field_change.recreated:
            entry["recreated"] = True
        modified_fields.append(entry)

    index_result, has_index_changes = _index_result(change, count)
    table_changes = _attribute_changes(change.old, change.new, _TABLE_ATTRIBUTES)
    if not (
        added_fields
        or removed_fields
        or modified_fields
        or renamed_fields
        or has_index_changes
        or table_changes
        or change.renamed
    ):
        return None
    fields_result: FieldsDiff = {}
    if added_fields:
        fields_result["added"] = [item.name for item in added_fields]
    if removed_fields:
        fields_result["removed"] = [item.name for item in removed_fields]
    if renamed_fields:
        fields_result["renamed"] = renamed_fields
    if modified_fields:
        fields_result["modified"] = modified_fields
    if added_fields:
        fields_result["added_details"] = [_added_field_detail(item) for item in added_fields]
    if removed_fields:
        fields_result["removed_classification"] = "breaking"
        fields_result["removed_reason"] = "Removing a field can break consumers and discard stored data."
    if renamed_fields:
        fields_result["renamed_classification"] = "breaking"
        fields_result["renamed_reason"] = "Renaming a field keeps its data but breaks code that uses the old name."
    result: TableDiff = {"name": change.new.name}
    if fields_result:
        result["fields"] = fields_result
    if index_result:
        result["indexes"] = index_result
    if change.renamed:
        result["renamed_from"] = change.old.name
    if table_changes:
        result["changes"] = table_changes
        result["classification"] = "potential_data_migration"
        result["reason"] = "Changing table metadata, permissions or triggers may alter schema behavior."
        count("potential_data_migration")
    return result


def _added_field_detail(item: Field) -> AddedDetail:
    if item.mandatory:
        return {
            "name": item.name,
            "classification": "potential_data_migration",
            "reason": "Adding a mandatory field can fail for existing rows without a value.",
        }
    return {"name": item.name, "classification": "additive"}


def _classify_field(change: _FieldChange, changes: dict[str, Change]) -> tuple[Classification, str]:
    old, new = change.old, change.new
    if change.recreated:
        return (
            "breaking",
            "The data type or extent changed: the incremental .df drops the field and adds it again, "
            "so the existing values of this field are lost.",
        )
    if "data_type" in changes:
        return (
            "potential_data_migration",
            "Widening integer to int64 is done in place; existing values are kept.",
        )
    if _character_length_reduced(old, new):
        return (
            "potential_data_migration",
            "Reducing a character field format length does not truncate stored data "
            "(OpenEdge stores variable length), but can truncate display or input.",
        )
    if "decimals" in changes and (new.decimals or 0) < (old.decimals or 0):
        return ("potential_data_migration", "Reducing DECIMALS rounds values that are stored from now on.")
    if changes.get("mandatory") == {"from": False, "to": True}:
        return ("potential_data_migration", "Making a field mandatory can fail when existing rows have no value.")
    if "mandatory" in changes:
        return ("potential_data_migration", "Changing whether a field is mandatory can affect existing rows.")
    changed_attribute = next(iter(changes))
    return (
        "potential_data_migration",
        f"Changing field {changed_attribute.replace('_', ' ')} may require data or application updates.",
    )


def _index_result(change: _TableChange, count: _Count) -> tuple[IndexesDiff, bool]:
    def of_kind(kind: str) -> list[_IndexChange]:
        return sorted((item for item in change.indexes if item.kind == kind), key=lambda item: _sort_key(item.name))

    added, removed, renamed, modified = of_kind("added"), of_kind("removed"), of_kind("renamed"), of_kind("modified")

    def is_key(index: Index | None) -> bool:
        return index is not None and (index.primary or index.unique)

    added_details: list[AddedDetail] = []
    for item in added:
        key = is_key(item.new)
        count("breaking" if key else "additive")
        detail: AddedDetail = {"name": item.name, "classification": "breaking" if key else "additive"}
        if key:
            detail["reason"] = "Adding a primary or unique index can constrain or invalidate existing data."
        added_details.append(detail)
    for _ in removed:
        count("breaking")
    renamed_result: list[Rename] = []
    for item in renamed:
        count("potential_data_migration")
        assert item.old_name is not None
        renamed_result.append({"from": item.old_name, "to": item.name})
    modified_result: list[IndexDiff] = []
    for item in modified:
        key = is_key(item.old) or is_key(item.new)
        classification: Classification = "breaking" if key and item.recreated else "potential_data_migration"
        count(classification)
        changes = _index_changes(item.old, item.new, change.old, change.new)
        reason = (
            "Changing a primary or unique index can invalidate keys or dependent data."
            if classification == "breaking"
            else "Changing an index definition can affect validation and query behavior."
        )
        # "recreated" comes right after the name when it is set.
        entry: IndexDiff = (
            {
                "name": item.name,
                "recreated": True,
                "changes": changes,
                "classification": classification,
                "reason": reason,
            }
            if item.recreated
            else {"name": item.name, "changes": changes, "classification": classification, "reason": reason}
        )
        modified_result.append(entry)
    result: IndexesDiff = {}
    if added:
        result["added"] = [item.name for item in added]
    if removed:
        result["removed"] = [item.name for item in removed]
    if renamed_result:
        result["renamed"] = renamed_result
    if modified_result:
        result["modified"] = modified_result
    if added_details:
        result["added_details"] = added_details
    if removed:
        result["removed_classification"] = "breaking"
        result["removed_reason"] = "Removing an index can break consumers or remove a key constraint."
    if change.primary_changed:
        result["primary_changed"] = True
    primary_or_unique: PrimaryOrUniqueIndexes = {}
    if added_keys := [item.name for item in added if is_key(item.new)]:
        primary_or_unique["added"] = added_keys
    if removed_keys := [item.name for item in removed if is_key(item.old)]:
        primary_or_unique["removed"] = removed_keys
    if modified_keys := [item["name"] for item in modified_result if item["classification"] == "breaking"]:
        primary_or_unique["modified"] = modified_keys
    if primary_or_unique:
        result["primary_or_unique"] = primary_or_unique
    return result, bool(added or removed or renamed or modified or change.primary_changed)


def _index_changes(old: Index | None, new: Index | None, old_table: Table, new_table: Table) -> dict[str, Change]:
    if old is None or new is None:
        return {}
    changes: dict[str, Change] = {}
    for attribute in ("unique", "primary", "active", "word", "description"):
        if getattr(old, attribute) != getattr(new, attribute):
            changes[attribute] = {"from": getattr(old, attribute), "to": getattr(new, attribute)}
    old_components = [_component_text(item, old_table) for item in old.components]
    new_components = [_component_text(item, new_table) for item in new.components]
    if old_components != new_components:
        changes["fields"] = {"from": old_components, "to": new_components}
    return changes


def _component_text(component: IndexField, table: Table) -> str:
    definition = table.find_field(component.name)
    data_type = definition.data_type if definition is not None else "?"
    text = f"{component.name} ({data_type})" + ("" if component.ascending else " DESCENDING")
    if component.abbreviated:
        text += " ABBREVIATED"
    return text


def _attribute_changes(old: object, new: object, attributes: tuple[str, ...]) -> dict[str, Change]:
    changes: dict[str, Change] = {}
    for attribute in attributes:
        before = getattr(old, attribute)
        after = getattr(new, attribute)
        if attribute == "triggers":
            before = [asdict(trigger) for trigger in before]
            after = [asdict(trigger) for trigger in after]
        if not _same(attribute, before, after):
            changes[attribute] = {"from": before, "to": after}
    return changes


def _character_length_reduced(old: Field, new: Field) -> bool:
    if "char" not in old.data_type.casefold() or "char" not in new.data_type.casefold():
        return False
    old_length = _character_length(old)
    new_length = _character_length(new)
    return old_length is not None and new_length is not None and new_length < old_length


def _character_length(item: Field) -> int | None:
    match = re.search(r"x\s*\(\s*(\d+)\s*\)", item.format or "", re.I)
    return int(match.group(1)) if match else None


# --------------------------------------------------------------------------- inputs


_GIT_TIMEOUT_SECONDS = 30


def _project_path(project_directory: Path | str, schema_file: str, argument: str, allow_outside_project: bool) -> Path:
    """Resolve a schema-file argument; a relative path is relative to the project directory.

    The resolved path (symlinks and ``..`` resolved) must be inside the project directory unless
    ``allow_outside_project`` is set.
    """
    directory = Path(project_directory).resolve()
    path = (directory / Path(schema_file).expanduser()).resolve()
    if not allow_outside_project and not path.is_relative_to(directory):
        raise ValueError(
            f"{argument} must be inside the project directory (the directory of openedge-project.json). "
            "Set OPENEDGE_SCHEMA_ALLOW_OUTSIDE_PROJECT=1 in the server environment to allow other locations."
        )
    return path


def _project_relative_schema_path(schema_file: str) -> str:
    path = Path(schema_file)
    if (
        not schema_file.strip()
        or path.is_absolute()
        or PureWindowsPath(schema_file).is_absolute()
        or PureWindowsPath(schema_file).anchor
        or ".." in PureWindowsPath(schema_file).parts
    ):
        raise ValueError("schema_file must be a .df path relative to the project directory.")
    _validate_df_path(schema_file, "schema_file")
    return path.as_posix()


def _validate_df_path(schema_file: str, argument: str = "schema file") -> None:
    if not schema_file.strip() or Path(schema_file).suffix.casefold() != ".df":
        raise ValueError(f"{argument} must identify a .df file.")


def _run_git(arguments: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=cwd,
            check=True,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Git did not respond within {_GIT_TIMEOUT_SECONDS} seconds (git {arguments[0]}).") from error


def _git_project_prefix(project_directory: Path) -> str:
    """Return the project directory's path inside its Git repository, as "" or "sub/dir/"."""
    try:
        result = _run_git(["rev-parse", "--show-prefix"], project_directory)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(
            f"Git ref comparison requires the project directory to be in a Git repository: {project_directory}"
        ) from error
    return result.stdout.decode("utf-8", errors="replace").strip()


def _git_schema_contents(project_directory: Path, ref: str, schema_file: str) -> bytes:
    """Read ``ref:schema_file`` (a repository-relative path) as a blob, without touching the working tree."""
    revision_path = f"{ref}:{schema_file}"
    try:
        result = _run_git(["cat-file", "blob", "--end-of-options", revision_path], project_directory)
    except (OSError, subprocess.CalledProcessError) as error:
        detail = ""
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise ValueError(f"Could not read Git schema '{revision_path}'{suffix}") from error
    return result.stdout
