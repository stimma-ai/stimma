"""One-off, exhaustive literal rewrite of persisted prompt history.

The command is intentionally schema-agnostic.  Prompt text has lived in plain
columns, JSON blobs, per-flow SQLite databases, and embedded image metadata over
Stimma's lifetime; discovering non-structural SQLite text cells is safer than
maintaining a prompt-column list which will eventually drift.  Identifier,
hash, and filesystem-locator columns are left to the dedicated media-identity
rewrite so a coincidental match cannot break a live path or foreign identity.

Dry-run is the default.  Apply mode must only be used while the Stimma backend
for the target sandbox is stopped.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import mmap
import socket
import subprocess
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import piexif
from filelock import FileLock, Timeout
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table


SQLITE_HEADER = b"SQLite format 3\x00"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
JPEG_HEADER = b"\xff\xd8"
SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
TEXT_SUFFIXES = {
    ".css", ".csv", ".html", ".ini", ".json", ".jsonl", ".log", ".md",
    ".py", ".toml", ".tsv", ".txt", ".xml", ".yaml", ".yml",
}
STRUCTURAL_COLUMN_NAMES = {
    "id", "original_filename", "cache_path", "external_path", "file_format", "file_hash", "file_path",
    "fingerprint", "folder_path", "locator", "locked_output_folder", "mime_type",
    "namespace", "object_key", "output_folder", "slug", "source_file_path",
    "state_locator", "storage_object_key", "thumbnail_paths", "version_num",
}
STRUCTURAL_COLUMN_SUFFIXES = (
    "_hash", "_id", "_ids", "_key", "_locator", "_path", "_slug",
)
STRUCTURAL_TABLE_COLUMNS = {
    ("agent_timers", "end_reason"),
    ("asset_markers", "source"),
    ("asset_migration_map", "status"),
    ("asset_migration_state", "phase"),
    ("asset_snapshots", "owner_kind"),
    ("asset_snapshots", "role"),
    ("assets", "asset_type"),
    ("assets", "origin_type"),
    ("assets", "state"),
    ("cached_provider_tools", "task_type"),
    ("cached_provider_tools", "task_types"),
    ("cached_provider_tools", "task_types"),
    ("chat_items", "item_type"),
    ("chat_items", "show_role"),
    ("contact_sheet_reviews", "author_kind"),
    ("contact_sheet_reviews", "kind"),
    ("delete_operation_items", "state"),
    ("delete_operation_items", "storage_kind"),
    ("delete_operations", "current_phase"),
    ("delete_operations", "kind"),
    ("delete_operations", "status"),
    ("flows", "execution_state"),
    ("generation_jobs", "generator_type"),
    ("generation_jobs", "output_context_kind"),
    ("generation_jobs", "output_disposition"),
    ("generation_jobs", "status"),
    ("generation_jobs", "task_type"),
    ("llm_traces", "trace_type"),
    ("managed_artifacts", "artifact_kind"),
    ("managed_artifacts", "owner_kind"),
    ("managed_artifacts", "state"),
    ("mcp_operations", "operation"),
    ("mcp_operations", "state"),
    ("media_actions", "action"),
    ("media_items", "clip_status"),
    ("media_items", "face_detection_status"),
    ("media_items", "metadata_status"),
    ("media_lineage", "relationship_type"),
    ("media_lineage", "task_type"),
    ("media_markers", "source"),
    ("media_owners", "role"),
    ("media_owners", "root_kind"),
    ("media_sidecars", "format"),
    ("pinned_tools", "task_type"),
    ("pinned_tools", "task_types"),
    ("pinned_tools", "task_types"),
    ("postprocessing_chain_runs", "status"),
    ("storage_objects", "kind"),
    ("storage_objects", "state"),
    ("task_defaults", "scope"),
    ("task_defaults", "task_type"),
    ("tools", "task_type"),
    ("user_tools", "task_types"),
    ("working_documents", "editor_type"),
}
NON_TEXT_COLUMN_TYPE_TOKENS = (
    "DATE", "TIME", "INT", "REAL", "FLOA", "DOUB", "NUM", "DEC", "BOOL",
)
PNG_TRAILING_DATA = b"__stimma_png_trailing_data__"
DEFAULT_SCAN_WORKERS = min(32, max(4, (os.cpu_count() or 4) + 4))


class RewriteError(RuntimeError):
    """A safety or verification failure."""


class JsonKeyCollisionError(RewriteError):
    pass


@dataclass(frozen=True)
class Rule:
    old: str
    new: str


class ReplacementPlan:
    """A non-cascading literal multi-replacement plan."""

    def __init__(self, rules: Sequence[Rule], *, ignore_case: bool = False):
        if not rules:
            raise RewriteError("At least one --replace OLD NEW pair is required")
        if any(rule.old == "" for rule in rules):
            raise RewriteError("Search terms may not be empty")

        normalize = str.casefold if ignore_case else (lambda value: value)
        normalized = [normalize(rule.old) for rule in rules]
        if len(set(normalized)) != len(normalized):
            raise RewriteError("Search terms must be unique")

        # A successful verification is impossible if replacement output itself
        # contains a search term.  Refuse swaps/cascades instead of claiming the
        # old value has disappeared when it has merely been reintroduced.
        for rule in rules:
            replacement = normalize(rule.new)
            for old in normalized:
                if old in replacement:
                    raise RewriteError(
                        "A replacement contains a search term; the requested rewrite "
                        "cannot finish with zero matches"
                    )

        flags = re.IGNORECASE if ignore_case else 0
        ordered = sorted(rules, key=lambda rule: len(rule.old), reverse=True)
        self.rules = tuple(rules)
        self.ignore_case = ignore_case
        self._ordered = ordered
        self._pattern = re.compile("|".join(f"({re.escape(rule.old)})" for rule in ordered), flags)

    def replace(self, value: str) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()
        def substitute(match: re.Match[str]) -> str:
            rule = self._ordered[match.lastindex - 1]
            counts[rule.old] += 1
            return rule.new

        return self._pattern.sub(substitute, value), counts

    def count(self, value: str) -> Counter[str]:
        return self.replace(value)[1]

    def has_match(self, value: str) -> bool:
        return self._pattern.search(value) is not None


def _rewrite_json_node(
    value: object,
    plan: ReplacementPlan,
    *,
    depth: int,
    preserved_strings: set[str] | None = None,
) -> tuple[object, Counter[str]]:
    if isinstance(value, str):
        if preserved_strings and value in preserved_strings:
            return value, Counter()
        return rewrite_structured_text(
            value, plan, _depth=depth + 1, preserved_strings=preserved_strings
        )
    if isinstance(value, list):
        total: Counter[str] = Counter()
        changed = False
        rewritten_items: list[object] = []
        for item in value:
            rewritten_item, counts = _rewrite_json_node(
                item, plan, depth=depth, preserved_strings=preserved_strings
            )
            if counts:
                total.update(counts)
                changed = True
            rewritten_items.append(rewritten_item)
        return (rewritten_items, total) if changed else (value, total)
    if isinstance(value, dict):
        total = Counter()
        changed = False
        rewritten_dict: dict[object, object] = {}
        for key, item in value.items():
            new_key = key
            if isinstance(key, str):
                new_key, key_counts = rewrite_structured_text(
                    key, plan, _depth=depth + 1, preserved_strings=preserved_strings
                )
                if key_counts:
                    total.update(key_counts)
                    changed = True
            new_item, item_counts = _rewrite_json_node(
                item, plan, depth=depth, preserved_strings=preserved_strings
            )
            if item_counts:
                total.update(item_counts)
                changed = True
            if new_key in rewritten_dict:
                raise JsonKeyCollisionError(
                    "Replacement would merge two JSON keys"
                )
            rewritten_dict[new_key] = new_item
        return (rewritten_dict, total) if changed else (value, total)
    return value, Counter()


def rewrite_structured_text(
    text: str,
    plan: ReplacementPlan,
    *,
    _depth: int = 0,
    preserved_strings: set[str] | None = None,
) -> tuple[str, Counter[str]]:
    """Rewrite plain text or JSON (including \\uXXXX-escaped and nested JSON).

    When ``text`` is valid JSON, string values (and keys) are rewritten after
    JSON decoding and re-serialized cleanly with ``ensure_ascii=False`` so
    Unicode escapes like ``Jos\\u00e9`` are caught and replacements containing
    quotes, backslashes, or newlines never corrupt valid JSON.
    """
    if preserved_strings and text in preserved_strings:
        return text, Counter()

    literal_match = plan.has_match(text)
    if not literal_match and "\\" not in text:
        return text, Counter()

    if _depth <= 4:
        stripped = text.strip()
        if len(stripped) >= 2 and (
            (stripped[0] == "{" and stripped[-1] == "}")
            or (stripped[0] == "[" and stripped[-1] == "]")
            or (stripped[0] == '"' and stripped[-1] == '"')
        ):
            try:
                parsed = json.loads(stripped)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list, str)):
                rewritten_node, counts = _rewrite_json_node(
                    parsed,
                    plan,
                    depth=_depth,
                    preserved_strings=preserved_strings,
                )
                if counts:
                    start = len(text) - len(text.lstrip())
                    end = len(text.rstrip())
                    leading = text[:start]
                    trailing = text[end:]
                    serialized = json.dumps(
                        rewritten_node,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    return f"{leading}{serialized}{trailing}", counts
                # Valid JSON had no matching strings or keys; never fall back to
                # raw text replacement, which would corrupt JSON numbers/booleans
                # or fail re-verification on numeric tokens like {"seed": 2026}.
                return text, Counter()
    return plan.replace(text)


def structured_text_has_match(
    text: str,
    plan: ReplacementPlan,
    *,
    preserved_strings: set[str] | None = None,
) -> bool:
    if preserved_strings and text in preserved_strings:
        return False
    literal_match = plan.has_match(text)
    if not literal_match and "\\" not in text:
        return False
    stripped = text.strip()
    if len(stripped) >= 2 and (
        (stripped[0] == "{" and stripped[-1] == "}")
        or (stripped[0] == "[" and stripped[-1] == "]")
        or (stripped[0] == '"' and stripped[-1] == '"')
    ):
        return bool(
            rewrite_structured_text(
                text, plan, preserved_strings=preserved_strings
            )[1]
        )
    return literal_match


@dataclass
class LocationResult:
    location: str
    occurrences: int
    values: int = 1


@dataclass
class ScanReport:
    locations: list[LocationResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def occurrences(self) -> int:
        return sum(item.occurrences for item in self.locations)

    @property
    def values(self) -> int:
        return sum(item.values for item in self.locations)

    def add(self, location: str, occurrences: int, values: int = 1) -> None:
        if occurrences:
            self.locations.append(LocationResult(location, occurrences, values))


@dataclass(frozen=True)
class ManagedObject:
    database: Path
    storage_id: int
    key: str

    @property
    def path(self) -> Path:
        return self.database.parent / "objects" / self.key


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def discover_databases(data_dir: Path) -> list[Path]:
    candidates = {
        path
        for pattern in (
            "stimma_v1.db", "*/stimma_v1.db",
            "stimma_v1.db.pre-migration", "*/stimma_v1.db.pre-migration",
            "*/flows/*/state.db", "*/equation_store/equations.db", "equation_store/equations.db",
        )
        for path in data_dir.glob(pattern)
    }
    return sorted(
        path for path in candidates
        if path.resolve() == path and path.is_file() and _is_sqlite(path)
    )


def _check_constrained_columns(
    table_sql: str | None, column_names: Sequence[str]
) -> set[str]:
    """Return column names referenced inside SQL CHECK (...) constraints."""
    if not table_sql or "check" not in table_sql.lower():
        return set()
    by_lower = {name.lower(): name for name in column_names}
    constrained: set[str] = set()
    sql = table_sql
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if (
            sql[i:i + 5].lower() == "check"
            and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"))
            and (i + 5 < n and not (sql[i + 5].isalnum() or sql[i + 5] == "_"))
        ):
            j = i + 5
            while j < n and sql[j].isspace():
                j += 1
            if j < n and sql[j] == "(":
                depth = 0
                expr_chars: list[str] = []
                k = j
                while k < n:
                    c = sql[k]
                    if c == "'":
                        k += 1
                        while k < n:
                            if sql[k] == "'":
                                if k + 1 < n and sql[k + 1] == "'":
                                    k += 2
                                    continue
                                k += 1
                                break
                            k += 1
                        expr_chars.append(" ")
                        continue
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            k += 1
                            break
                    expr_chars.append(c)
                    k += 1
                expr = "".join(expr_chars)
                for token in re.findall(
                    r'"([^"]+)"|`([^`]+)`|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_]*)',
                    expr,
                ):
                    ident = next(part for part in token if part)
                    matched = by_lower.get(ident.lower())
                    if matched is not None:
                        constrained.add(matched)
                i = k
                continue
        i += 1
    return constrained


def _iter_classified_columns(
    connection: sqlite3.Connection,
) -> Iterator[tuple[str, str, bool]]:
    """Yield (table_name, column_name, is_structural) for non-virtual visible columns."""
    tables = connection.execute(
        "SELECT name, sql FROM sqlite_schema "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    virtual_names = {
        name for name, sql in tables
        if sql and sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE")
    }
    shadow_prefixes = tuple(f"{name}_" for name in virtual_names)
    for table_name, table_sql in tables:
        if table_name in virtual_names or (shadow_prefixes and table_name.startswith(shadow_prefixes)):
            continue
        columns = list(connection.execute(f"PRAGMA table_xinfo({_quote(table_name)})"))
        check_cols = _check_constrained_columns(
            table_sql, [col[1] for col in columns]
        )
        for column in columns:
            column_name = column[1]
            column_type = column[2] or ""
            is_pk = column[5] != 0 if len(column) > 5 else False
            hidden = column[6] if len(column) > 6 else 0
            if hidden != 0:
                continue
            structural = is_pk or _is_structural_column(
                column_name,
                table_name=table_name,
                column_type=column_type,
                check_constrained=(column_name in check_cols),
            )
            yield table_name, column_name, structural


def _database_text_columns(connection: sqlite3.Connection) -> Iterator[tuple[str, str]]:
    for table_name, column_name, is_structural in _iter_classified_columns(connection):
        if not is_structural:
            yield table_name, column_name


def _is_structural_column(
    column_name: str,
    *,
    table_name: str = "",
    column_type: str = "",
    check_constrained: bool = False,
) -> bool:
    if check_constrained:
        return True
    upper_type = column_type.upper()
    if any(token in upper_type for token in NON_TEXT_COLUMN_TYPE_TOKENS):
        return True
    lowered = column_name.lower()
    if table_name and (table_name.lower(), lowered) in STRUCTURAL_TABLE_COLUMNS:
        return True
    return (
        lowered in STRUCTURAL_COLUMN_NAMES
        or lowered.endswith(STRUCTURAL_COLUMN_SUFFIXES)
    )


def _database_value_text(value: object) -> tuple[str, bool] | None:
    if isinstance(value, str):
        return value, False
    if isinstance(value, bytes) and b"\x00" not in value:
        try:
            return value.decode("utf-8"), True
        except UnicodeDecodeError:
            return None
    return None


def _merge_simple_vocabulary_associations(
    connection: sqlite3.Connection,
    *,
    table: str,
    vocabulary_column: str,
    survivor_id: int,
    duplicate_id: int,
) -> None:
    columns = [row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")]
    if vocabulary_column not in columns:
        return
    quoted_columns = ", ".join(_quote(column) for column in columns)
    select_columns = ", ".join(
        "?" if column == vocabulary_column else _quote(column)
        for column in columns
    )
    connection.execute(
        f"INSERT OR IGNORE INTO {_quote(table)} ({quoted_columns}) "
        f"SELECT {select_columns} FROM {_quote(table)} "
        f"WHERE {_quote(vocabulary_column)} = ?",
        (survivor_id, duplicate_id),
    )
    connection.execute(
        f"DELETE FROM {_quote(table)} WHERE {_quote(vocabulary_column)} = ?",
        (duplicate_id,),
    )


def _merge_soft_vocabulary_associations(
    connection: sqlite3.Connection,
    *,
    table: str,
    vocabulary_column: str,
    survivor_id: int,
    duplicate_id: int,
) -> None:
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")}
    if vocabulary_column not in columns or "deleted_at" not in columns:
        return
    # Non-conflicting rows move directly. A conflicting live row is first
    # retired, then remapped as historical data after it no longer participates
    # in the partial unique index.
    connection.execute(
        f"UPDATE OR IGNORE {_quote(table)} SET {_quote(vocabulary_column)} = ? "
        f"WHERE {_quote(vocabulary_column)} = ?",
        (survivor_id, duplicate_id),
    )
    connection.execute(
        f"UPDATE {_quote(table)} SET deleted_at = COALESCE(deleted_at, CURRENT_TIMESTAMP), "
        f"{_quote(vocabulary_column)} = ? WHERE {_quote(vocabulary_column)} = ?",
        (survivor_id, duplicate_id),
    )


def _rewrite_normalized_vocabularies(
    connection: sqlite3.Connection,
    plan: ReplacementPlan,
    *,
    location_prefix: str,
) -> ScanReport:
    """Rewrite/merge normalized vocabularies without violating unique indexes.

    A literal replacement can collapse e.g. ``private portrait`` and
    ``clean portrait`` to the same final label. Keep the existing canonical
    row when possible, union its associations, then remove the redundant row
    inside the same transaction. Tags and markers use the same treatment.
    """
    report = ScanReport()
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'"
        )
    }
    specs = (
        (
            "tags",
            "tag_text",
            (("media_tags", "tag_id", False), ("asset_tags", "tag_id", True)),
        ),
        (
            "markers",
            "name",
            (("media_markers", "marker_id", False), ("asset_markers", "marker_id", True)),
        ),
    )
    for table, text_column, associations in specs:
        if table not in tables:
            continue
        columns = {
            row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")
        }
        if not {"id", text_column}.issubset(columns):
            continue
        rows = list(connection.execute(
            f"SELECT id, {_quote(text_column)} FROM {_quote(table)} ORDER BY id"
        ))
        grouped: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
        total_occurrences = 0
        changed_values = 0
        for vocabulary_id, original in rows:
            rewritten, counts = plan.replace(original)
            occurrences = sum(counts.values())
            grouped[rewritten].append((vocabulary_id, original, occurrences))
            if occurrences:
                total_occurrences += occurrences
                changed_values += 1

        for final_text, candidates in grouped.items():
            if not any(occurrences for _item_id, _original, occurrences in candidates):
                continue
            unchanged = [candidate for candidate in candidates if candidate[1] == final_text]
            survivor = min(unchanged or candidates, key=lambda candidate: candidate[0])
            survivor_id = survivor[0]
            for duplicate_id, _original, _occurrences in candidates:
                if duplicate_id == survivor_id:
                    continue
                for association_table, association_column, soft_delete in associations:
                    if association_table not in tables:
                        continue
                    merge = (
                        _merge_soft_vocabulary_associations
                        if soft_delete
                        else _merge_simple_vocabulary_associations
                    )
                    merge(
                        connection,
                        table=association_table,
                        vocabulary_column=association_column,
                        survivor_id=survivor_id,
                        duplicate_id=duplicate_id,
                    )
                connection.execute(
                    f"DELETE FROM {_quote(table)} WHERE id = ?", (duplicate_id,)
                )
            connection.execute(
                f"UPDATE {_quote(table)} SET {_quote(text_column)} = ? WHERE id = ?",
                (final_text, survivor_id),
            )

        report.add(
            f"{location_prefix}:{table}.{text_column}",
            total_occurrences,
            changed_values,
        )
    return report


def scan_database(path: Path, plan: ReplacementPlan) -> ScanReport:
    report = ScanReport()
    uri = f"{path.as_uri()}?mode=ro"
    # closing() as well as the connection context manager: sqlite3's own
    # __exit__ only commits, it never closes, and a leaked reader keeps the
    # WAL sidecars alive for the rest of the process.
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only = ON")
        for table_name, column_name in _database_text_columns(connection):
            sql = (
                f"SELECT {_quote(column_name)} FROM {_quote(table_name)} "
                f"WHERE typeof({_quote(column_name)}) IN ('text', 'blob')"
            )
            occurrences = 0
            values = 0
            for (value,) in connection.execute(sql):
                decoded = _database_value_text(value)
                if decoded is None:
                    continue
                count = sum(rewrite_structured_text(decoded[0], plan)[1].values())
                if count:
                    occurrences += count
                    values += 1
            report.add(f"{path.name}:{table_name}.{column_name}", occurrences, values)
    return report


def rewrite_database(
    path: Path, plan: ReplacementPlan, *, vacuum: bool = True
) -> ScanReport:
    report = ScanReport()
    connection = sqlite3.connect(path, timeout=1)
    try:
        connection.execute("PRAGMA busy_timeout = 1000")
        if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("BEGIN EXCLUSIVE")

        def replace_value(value: object) -> object:
            decoded = _database_value_text(value)
            if decoded is None:
                return value
            rewritten = rewrite_structured_text(decoded[0], plan)[0]
            return rewritten.encode("utf-8") if decoded[1] else rewritten

        def has_match(value: object) -> int:
            decoded = _database_value_text(value)
            return int(decoded is not None and structured_text_has_match(decoded[0], plan))

        connection.create_function("stimma_rewrite", 1, replace_value)
        connection.create_function("stimma_has_rewrite", 1, has_match)
        _merge_report(
            report,
            _rewrite_normalized_vocabularies(
                connection,
                plan,
                location_prefix=path.name,
            ),
        )
        for table_name, column_name in _database_text_columns(connection):
            quoted_table = _quote(table_name)
            quoted_column = _quote(column_name)
            values = list(connection.execute(
                f"SELECT {quoted_column} FROM {quoted_table} "
                f"WHERE typeof({quoted_column}) IN ('text', 'blob') "
                f"AND stimma_has_rewrite({quoted_column})"
            ))
            if not values:
                continue
            occurrences = sum(
                sum(rewrite_structured_text(_database_value_text(value)[0], plan)[1].values())
                for (value,) in values
            )
            connection.execute(
                f"UPDATE {quoted_table} SET {quoted_column} = stimma_rewrite({quoted_column}) "
                f"WHERE typeof({quoted_column}) IN ('text', 'blob') "
                f"AND stimma_has_rewrite({quoted_column})"
            )
            report.add(f"{path.name}:{table_name}.{column_name}", occurrences, len(values))

        remaining = scan_database_connection(connection, plan)
        if remaining.occurrences:
            raise RewriteError(f"Verification found {remaining.occurrences} remaining matches in {path}")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RewriteError(f"SQLite integrity check failed for {path}: {integrity}")
        connection.commit()
    except sqlite3.OperationalError as exc:
        connection.rollback()
        if "locked" in str(exc).lower():
            raise RewriteError(
                f"Database is locked: {path}. Stop the Stimma backend and try again."
            ) from exc
        raise
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if vacuum:
        vacuum_database(path)
    return report


def vacuum_database(path: Path) -> None:
    """Checkpoint and rebuild a DB so replaced text is absent from free pages."""
    connection = sqlite3.connect(path, timeout=1)
    try:
        connection.execute("PRAGMA busy_timeout = 1000")
        original_journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if original_journal_mode == "wal":
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA secure_delete = ON")
        for table in fts_tables(connection):
            qtable = _quote(table)
            connection.execute(f"INSERT INTO {qtable}({qtable}) VALUES ('optimize')")
        connection.commit()
        connection.execute("VACUUM")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RewriteError(f"SQLite integrity check failed after VACUUM for {path}: {integrity}")
        if original_journal_mode == "wal":
            checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and checkpoint[0] != 0:
                raise RewriteError(f"Could not fully checkpoint WAL after VACUUM for {path}")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            raise RewriteError(
                f"Database is locked: {path}. Stop the Stimma backend and try again."
            ) from exc
        raise
    finally:
        connection.close()

    # SQLite keeps the -wal/-shm sidecars on close here, so a privacy scrub has
    # to remove them itself. This is only safe because every reader in this
    # module is closed rather than merely committed: unlinking -shm out from
    # under a live connection makes its next statement fail SQLITE_IOERR_VNODE.
    for suffix in ("-journal", "-wal", "-shm"):
        companion = Path(f"{path}{suffix}")
        if companion.exists():
            if suffix != "-shm" and companion.stat().st_size:
                raise RewriteError(f"SQLite left a nonempty {suffix} after vacuum: {path.name}")
            companion.unlink()


def scan_database_connection(connection: sqlite3.Connection, plan: ReplacementPlan) -> ScanReport:
    report = ScanReport()
    for table_name, column_name in _database_text_columns(connection):
        quoted_table = _quote(table_name)
        quoted_column = _quote(column_name)
        occurrences = 0
        values = 0
        for (value,) in connection.execute(
            f"SELECT {quoted_column} FROM {quoted_table} "
            f"WHERE typeof({quoted_column}) IN ('text', 'blob')"
        ):
            decoded = _database_value_text(value)
            if decoded is None:
                continue
            count = sum(rewrite_structured_text(decoded[0], plan)[1].values())
            if count:
                occurrences += count
                values += 1
        report.add(f"{table_name}.{column_name}", occurrences, values)
    return report


def assert_databases_writable(databases: Iterable[Path]) -> None:
    """Prove every DB can take an exclusive lock before changing any surface."""
    for database in databases:
        try:
            with closing(sqlite3.connect(database, timeout=1)) as connection:
                connection.execute("PRAGMA busy_timeout = 1000")
                connection.execute("BEGIN EXCLUSIVE")
                connection.rollback()
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower():
                raise RewriteError(
                    f"Database is locked: {database}. Stop the Stimma backend and try again."
                ) from exc
            raise


def _png_chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    if not data.startswith(PNG_HEADER):
        raise RewriteError("Invalid PNG signature")
    offset = len(PNG_HEADER)
    while offset < len(data):
        if offset + 12 > len(data):
            raise RewriteError("Truncated PNG chunk")
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        chunk_type = data[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(data):
            raise RewriteError("Truncated PNG payload")
        payload = data[offset + 8:offset + 8 + length]
        expected_crc = struct.unpack(">I", data[offset + 8 + length:end])[0]
        actual_crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        if expected_crc != actual_crc:
            raise RewriteError(f"PNG chunk {chunk_type!r} has an invalid CRC")
        yield chunk_type, payload
        offset = end
        if chunk_type == b"IEND":
            # The PNG spec ends at IEND, but a meaningful number of real-world
            # files have harmless encoder/app detritus after it. Preserve those
            # bytes exactly instead of rejecting an otherwise parseable image.
            if offset < len(data):
                yield PNG_TRAILING_DATA, data[offset:]
            return
    raise RewriteError("PNG has no IEND chunk")


def _pack_png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload)) + chunk_type + payload
        + struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
    )


def _replace_encoded_text(raw: bytes, plan: ReplacementPlan, encoding: str) -> tuple[bytes, int]:
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        return raw, 0
    rewritten, counts = rewrite_structured_text(text, plan)
    occurrences = sum(counts.values())
    if not occurrences:
        return raw, 0
    try:
        return rewritten.encode(encoding), occurrences
    except UnicodeEncodeError as exc:
        raise RewriteError(f"Replacement cannot be represented as {encoding}") from exc


def _rewrite_exif_value(value: object, plan: ReplacementPlan) -> tuple[object, int]:
    if isinstance(value, str):
        rewritten, counts = rewrite_structured_text(value, plan)
        return rewritten, sum(counts.values())
    if isinstance(value, bytes):
        if value.startswith(b"UNICODE\x00"):
            rewritten, count = _replace_encoded_text(value[8:], plan, "utf-16-be")
            return b"UNICODE\x00" + rewritten, count
        # Current Stimma metadata uses UTF-8 in UserComment/MakerNote.  UTF-8
        # is also byte-identical to EXIF ASCII for ordinary ASCII prompts.
        rewritten, count = _replace_encoded_text(value, plan, "utf-8")
        if count:
            return rewritten, count
        # Windows XP* EXIF tags use UTF-16LE without the UserComment prefix.
        rewritten, count = _replace_encoded_text(value, plan, "utf-16-le")
        return rewritten, count
    if isinstance(value, tuple):
        rewritten_items = []
        total = 0
        for item in value:
            rewritten, count = _rewrite_exif_value(item, plan)
            rewritten_items.append(rewritten)
            total += count
        return tuple(rewritten_items), total
    if isinstance(value, list):
        rewritten_items = []
        total = 0
        for item in value:
            rewritten, count = _rewrite_exif_value(item, plan)
            rewritten_items.append(rewritten)
            total += count
        return rewritten_items, total
    if isinstance(value, dict):
        total = 0
        rewritten_dict = {}
        for key, item in value.items():
            rewritten, count = _rewrite_exif_value(item, plan)
            rewritten_dict[key] = rewritten
            total += count
        return rewritten_dict, total
    return value, 0


def _rewrite_exif_payload(payload: bytes, plan: ReplacementPlan, *, png: bool) -> tuple[bytes, int]:
    load_payload = b"Exif\x00\x00" + payload if png and not payload.startswith(b"Exif\x00\x00") else payload
    try:
        exif = piexif.load(load_payload)
        rewritten, count = _rewrite_exif_value(exif, plan)
        if not count:
            return payload, 0
        dumped = piexif.dump(rewritten)
        if png and dumped.startswith(b"Exif\x00\x00"):
            dumped = dumped[6:]
        return dumped, count
    except Exception as exc:
        # Fail closed only when the unreadable EXIF payload visibly contains a
        # target UTF-8 term.  Unrelated malformed camera EXIF is preserved.
        decoded = payload.decode("utf-8", errors="ignore")
        if plan.has_match(decoded):
            raise RewriteError("Matched text exists in EXIF that could not be safely rewritten") from exc
        return payload, 0


def _replace_png_text_field(
    raw: bytes, plan: ReplacementPlan
) -> tuple[bytes, int, bool]:
    """Rewrite a PNG tEXt/zTXt value, decoding UTF-8 first with Latin-1 fallback.

    Returns ``(encoded_bytes, count, promote_to_itxt)``. If the rewritten value
    cannot be represented in Latin-1 (or matched non-ASCII UTF-8 bytes), callers
    promote the chunk to UTF-8 ``iTXt`` instead of failing or corrupting text.
    """
    decoded_utf8: str | None = None
    try:
        decoded_utf8 = raw.decode("utf-8")
    except UnicodeDecodeError:
        decoded_utf8 = None

    if decoded_utf8 is not None:
        rewritten, counts = rewrite_structured_text(decoded_utf8, plan)
        count = sum(counts.values())
        if count:
            raw_is_ascii = raw.isascii()
            try:
                encoded_latin1 = rewritten.encode("latin-1")
            except UnicodeEncodeError:
                return rewritten.encode("utf-8"), count, True
            if raw_is_ascii:
                return encoded_latin1, count, False
            return rewritten.encode("utf-8"), count, True
        if raw.isascii():
            return raw, 0, False

    decoded_latin1 = raw.decode("latin-1")
    rewritten, counts = rewrite_structured_text(decoded_latin1, plan)
    count = sum(counts.values())
    if not count:
        return raw, 0, False
    try:
        return rewritten.encode("latin-1"), count, False
    except UnicodeEncodeError:
        return rewritten.encode("utf-8"), count, True


def rewrite_png_bytes(data: bytes, plan: ReplacementPlan) -> tuple[bytes, int]:
    output = bytearray(PNG_HEADER)
    total = 0
    for chunk_type, payload in _png_chunks(data):
        if chunk_type == PNG_TRAILING_DATA:
            output.extend(payload)
            continue
        out_type = chunk_type
        rewritten = payload
        count = 0
        if chunk_type == b"tEXt":
            if b"\x00" not in payload:
                raise RewriteError("Malformed PNG tEXt chunk")
            keyword, text = payload.split(b"\x00", 1)
            new_keyword, count1 = _replace_encoded_text(keyword, plan, "latin-1")
            new_text, count2, promote = _replace_png_text_field(text, plan)
            count = count1 + count2
            if promote:
                out_type = b"iTXt"
                rewritten = new_keyword + b"\x00\x00\x00\x00\x00" + new_text
            else:
                rewritten = new_keyword + b"\x00" + new_text
        elif chunk_type == b"zTXt":
            if b"\x00" not in payload:
                raise RewriteError("Malformed PNG zTXt chunk")
            keyword, compressed = payload.split(b"\x00", 1)
            if not compressed or compressed[0] != 0:
                raise RewriteError("Unsupported PNG zTXt compression")
            text = zlib.decompress(compressed[1:])
            new_keyword, count1 = _replace_encoded_text(keyword, plan, "latin-1")
            new_text, count2, promote = _replace_png_text_field(text, plan)
            count = count1 + count2
            if promote:
                out_type = b"iTXt"
                rewritten = new_keyword + b"\x00\x01\x00\x00\x00" + zlib.compress(new_text)
            else:
                rewritten = new_keyword + b"\x00\x00" + zlib.compress(new_text)
        elif chunk_type == b"iTXt":
            if b"\x00" not in payload:
                raise RewriteError("Malformed PNG iTXt chunk")
            keyword, remainder = payload.split(b"\x00", 1)
            if len(remainder) < 2:
                raise RewriteError("Malformed PNG iTXt chunk")
            flag, method, remainder = remainder[:1], remainder[1:2], remainder[2:]
            parts = remainder.split(b"\x00", 2)
            if len(parts) != 3:
                raise RewriteError("Malformed PNG iTXt chunk")
            language, translated, text = parts
            if flag == b"\x01":
                text = zlib.decompress(text)
            elif flag != b"\x00":
                raise RewriteError("Unsupported PNG iTXt compression flag")
            new_keyword, count1 = _replace_encoded_text(keyword, plan, "latin-1")
            new_translated, count2 = _replace_encoded_text(translated, plan, "utf-8")
            new_text, count3 = _replace_encoded_text(text, plan, "utf-8")
            if flag == b"\x01":
                new_text = zlib.compress(new_text)
            rewritten = (
                new_keyword + b"\x00" + flag + method + language + b"\x00"
                + new_translated + b"\x00" + new_text
            )
            count = count1 + count2 + count3
        elif chunk_type == b"eXIf":
            rewritten, count = _rewrite_exif_payload(payload, plan, png=True)
        total += count
        output.extend(_pack_png_chunk(out_type, rewritten))
    return bytes(output), total


def rewrite_jpeg_bytes(data: bytes, plan: ReplacementPlan) -> tuple[bytes, int]:
    if not data.startswith(JPEG_HEADER):
        raise RewriteError("Invalid JPEG signature")
    output = bytearray(JPEG_HEADER)
    offset = 2
    total = 0
    while offset < len(data):
        if data[offset] != 0xFF:
            raise RewriteError("Malformed JPEG marker stream")
        marker_start = offset
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            raise RewriteError("Truncated JPEG marker")
        marker = data[offset]
        offset += 1
        marker_prefix = data[marker_start:offset]
        if marker == 0xDA:  # Start of scan: compressed pixels continue to EOF.
            output.extend(data[marker_start:])
            return bytes(output), total
        if marker in {0x01, *range(0xD0, 0xDA)}:
            output.extend(marker_prefix)
            continue
        if offset + 2 > len(data):
            raise RewriteError("Truncated JPEG segment length")
        length = struct.unpack(">H", data[offset:offset + 2])[0]
        if length < 2 or offset + length > len(data):
            raise RewriteError("Invalid JPEG segment length")
        payload = data[offset + 2:offset + length]
        rewritten = payload
        count = 0
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            rewritten, count = _rewrite_exif_payload(payload, plan, png=False)
        elif marker == 0xFE:  # COM
            rewritten, count = _replace_encoded_text(payload, plan, "utf-8")
            if not count:
                rewritten, count = _replace_encoded_text(payload, plan, "latin-1")
        elif marker == 0xE1 and (
            payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00")
            or payload.startswith(b"http://ns.adobe.com/xmp/extension/\x00")
        ):
            header, xml = payload.split(b"\x00", 1)
            new_xml, count = _replace_encoded_text(xml, plan, "utf-8")
            rewritten = header + b"\x00" + new_xml
        if len(rewritten) + 2 > 0xFFFF:
            raise RewriteError("Rewritten JPEG metadata segment exceeds 64 KiB")
        output.extend(marker_prefix)
        output.extend(struct.pack(">H", len(rewritten) + 2))
        output.extend(rewritten)
        total += count
        offset += length
    return bytes(output), total


def rewrite_payload_bytes(data: bytes, path: Path, plan: ReplacementPlan) -> tuple[bytes, int]:
    if data.startswith(PNG_HEADER):
        return rewrite_png_bytes(data, plan)
    if data.startswith(JPEG_HEADER):
        return rewrite_jpeg_bytes(data, plan)
    if b"\x00" in data:
        return data, 0
    rewritten, count = _replace_encoded_text(data, plan, "utf-8")
    return rewritten, count


def _file_times_ns(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_atime_ns, stat.st_mtime_ns


def _restore_file_times(path: Path, times_ns: tuple[int, int]) -> None:
    current = _file_times_ns(path)
    if current != times_ns:
        os.utime(path, ns=times_ns)


def _read_bytes_preserving_times(path: Path) -> tuple[bytes, tuple[int, int]]:
    """Read a file without leaving its access or modification time changed."""
    times_ns = _file_times_ns(path)
    try:
        return path.read_bytes(), times_ns
    finally:
        _restore_file_times(path, times_ns)


def _hash_file_preserving_times(digest: "hashlib._Hash", path: Path) -> None:
    times_ns = _file_times_ns(path)
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    finally:
        _restore_file_times(path, times_ns)


def _payload_hash(path: Path) -> str:
    digest = hashlib.sha256()
    if path.is_file():
        _hash_file_preserving_times(digest, path)
        return digest.hexdigest()
    digest.update(b"stimma-directory-v1\x00")
    for candidate in sorted(
        (item for item in path.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(path).as_posix(),
    ):
        relative = candidate.relative_to(path).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        _hash_file_preserving_times(digest, candidate)
    return digest.hexdigest()


def _payload_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _backup_path(source: Path, *, data_dir: Path, backup_dir: Path) -> Path:
    return backup_dir / "sandbox" / source.relative_to(data_dir)


def backup_files(paths: Iterable[Path], *, data_dir: Path, backup_dir: Path) -> None:
    for source in sorted(set(paths)):
        if not source.exists():
            continue
        destination = _backup_path(source, data_dir=data_dir, backup_dir=backup_dir)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)


def backup_databases(paths: Iterable[Path], *, data_dir: Path, backup_dir: Path) -> None:
    """Create transactionally consistent SQLite backups, including WAL data."""
    for source in sorted(set(paths)):
        destination = _backup_path(source, data_dir=data_dir, backup_dir=backup_dir)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(source)) as source_connection, closing(sqlite3.connect(destination)) as target:
            source_connection.backup(target)


@dataclass
class RewriteSummary:
    database_report: ScanReport = field(default_factory=ScanReport)
    file_report: ScanReport = field(default_factory=ScanReport)

    @property
    def occurrences(self) -> int:
        return self.database_report.occurrences + self.file_report.occurrences


@dataclass(frozen=True)
class ScanJob:
    surface: str
    path: Path
    description: str


def _new_progress(console: Console) -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        TaskProgressColumn(show_speed=True),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=False,
        refresh_per_second=4,
    )


def _phase(console: Console, message: str) -> None:
    console.print(message)


def _merge_report(target: ScanReport, source: ScanReport) -> None:
    target.locations.extend(source.locations)
    target.errors.extend(source.errors)


def _scan_job(job: ScanJob, plan: ReplacementPlan) -> tuple[str, ScanReport]:
    if job.surface == "database":
        return job.surface, scan_database(job.path, plan)
    return job.surface, scan_managed_payload(job.path, plan)


def _parallel_scan_jobs(
    jobs: Sequence[ScanJob],
    plan: ReplacementPlan,
    *,
    workers: int,
    progress: Progress,
    task_id,
    summary: RewriteSummary,
) -> None:
    """Run a bounded set of read-only scan jobs and merge on the main thread."""
    if not jobs:
        return
    pending: dict[concurrent.futures.Future, ScanJob] = {}
    job_iterator = iter(jobs)
    max_pending = max(workers, workers * 4)

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="prompt-rewrite-scan",
    ) as executor:
        for _ in range(min(max_pending, len(jobs))):
            job = next(job_iterator)
            pending[executor.submit(_scan_job, job, plan)] = job

        while pending:
            done, _not_done = concurrent.futures.wait(
                pending,
                timeout=1,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                progress.update(
                    task_id,
                    description=f"Scanning: {len(pending)} active/queued jobs remain",
                )
                continue
            for future in done:
                job = pending.pop(future)
                surface, report = future.result()
                target = (
                    summary.database_report
                    if surface == "database"
                    else summary.file_report
                )
                _merge_report(target, report)
                progress.update(task_id, description=job.description)
                progress.advance(task_id)
                try:
                    next_job = next(job_iterator)
                except StopIteration:
                    continue
                pending[executor.submit(_scan_job, next_job, plan)] = next_job


def fts_tables(connection: sqlite3.Connection) -> list[str]:
    return [
        name for name, sql in connection.execute(
            "SELECT name, sql FROM sqlite_schema WHERE type='table' AND sql IS NOT NULL"
        )
        if re.search(r"\bUSING\s+fts5\s*\(", sql, re.IGNORECASE)
    ]


def verify_database(path: Path, plan: ReplacementPlan) -> None:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        remaining = scan_database_connection(connection, plan)
        if remaining.occurrences:
            raise RewriteError(f"{path.name}: {remaining.occurrences} remaining SQLite matches")
        for table in fts_tables(connection):
            quoted = _quote(table)
            for rule in plan.rules:
                if table == "media_text_search":
                    found = library_search_hit(connection, rule.old)
                else:
                    phrase = '"' + rule.old.replace('"', '""') + '"'
                    found = connection.execute(
                        f"SELECT 1 FROM {quoted} WHERE {quoted} MATCH ? LIMIT 1", (phrase,)
                    ).fetchone()
                if found:
                    raise RewriteError(f"{path.name}: {table} still returns a target search hit")
    if raw_match(path, plan):
        raise RewriteError(f"{path.name}: target bytes remain after vacuum (possibly a structural value)")


def library_search_hit(connection: sqlite3.Connection, term: str) -> bool:
    from sqlalchemy import select
    from sqlalchemy.dialects import sqlite
    from database import Asset, AssetRevision, MediaItem
    from utils.query_builder import asset_text_predicate

    if not any(character.isalnum() for character in term):
        return False
    query = (
        select(Asset.id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
        .where(Asset.deleted_at.is_(None), asset_text_predicate(term, asset_join=True))
        .limit(1)
        .compile(dialect=sqlite.dialect(), compile_kwargs={"render_postcompile": True})
    )
    return connection.execute(str(query), tuple(query.params[key] for key in query.positiontup)).fetchone() is not None


def raw_match(path: Path, plan: ReplacementPlan) -> bool:
    """Look for literal text in opaque payloads without reading them into memory."""
    flags = re.IGNORECASE if plan.ignore_case else 0
    if not path.stat().st_size:
        return False
    times = _file_times_ns(path)
    try:
        with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            for rule in plan.rules:
                encoded = {
                    rule.old.encode("utf-8"),
                    rule.old.encode("utf-16-le"),
                    rule.old.encode("utf-16-be"),
                    json.dumps(rule.old, ensure_ascii=True)[1:-1].encode("ascii"),
                }
                if any(raw_contains(data, needle, flags) for needle in encoded):
                    return True
        return False
    finally:
        if _file_times_ns(path)[0] != times[0]:
            _restore_file_times(path, times)


def raw_contains(data: mmap.mmap, needle: bytes, flags: int) -> bool:
    return bool(re.search(re.escape(needle), data, flags)) if flags else data.find(needle) >= 0


def object_key(digest: str) -> str:
    return f"sha256/{digest[:2]}/{digest[2:4]}/{digest}"


def managed_path(database: Path, key: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", Path(key).name) or key != object_key(Path(key).name):
        raise RewriteError("Invalid managed object key")
    path = database.parent / "objects" / key
    if path.resolve() != path:
        raise RewriteError(f"Managed object traverses a symlink: {Path(key).name}")
    return path


def managed_objects(databases: Sequence[Path]) -> list[ManagedObject]:
    objects = []
    for database in databases:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            cols = {row[1] for row in connection.execute("PRAGMA table_info(storage_objects)")}
            if not {"id", "kind", "object_key"}.issubset(cols):
                continue
            active = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
            for storage_id, key in connection.execute(
                f"SELECT id, object_key FROM storage_objects WHERE kind='managed'{active}"
            ):
                if not key:
                    raise RewriteError(f"{database.name}: managed storage row has no object key")
                path = managed_path(database, key)
                if not path.exists():
                    raise RewriteError(f"{database.name}: missing managed object {Path(key).name}")
                objects.append(ManagedObject(database, storage_id, key))
    return objects


def payload_members(path: Path) -> Iterator[Path]:
    for member in sorted(path.rglob("*")) if path.is_dir() else (path,):
        if member.is_symlink() or member.resolve() != member:
            raise RewriteError(f"Symlink inside managed payload {path.name}")
        if member.is_file():
            yield member
        elif not member.is_dir():
            raise RewriteError(f"Unsupported non-regular file inside managed payload {path.name}")


def read_prefix(path: Path) -> bytes:
    times = _file_times_ns(path)
    with path.open("rb") as handle:
        prefix = handle.read(16)
    if _file_times_ns(path)[0] != times[0]:
        _restore_file_times(path, times)
    return prefix


def mp4_metadata(path: Path, plan: ReplacementPlan) -> tuple[list[str], int]:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise RewriteError("ffprobe is required to inspect managed MP4 metadata")
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
         "-of", "json", str(path)],
        capture_output=True, check=False,
    )
    if probe.returncode:
        raise RewriteError(f"Could not inspect MP4 metadata: {path.name}")
    data = json.loads(probe.stdout)
    sections = [
        ("-metadata", data.get("format", {})),
        *((f"-metadata:s:{stream['index']}", stream) for stream in data.get("streams", [])),
        *((f"-metadata:c:{idx}", chapter) for idx, chapter in enumerate(data.get("chapters", []))),
    ]
    options = []
    total = 0
    for opt, section in sections:
        tags = section.get("tags", {})
        replacements = {}
        names = set()
        for name, value in tags.items():
            new_name, name_hits = plan.replace(name)
            new_value, value_hits = rewrite_structured_text(value, plan)
            folded = new_name.casefold()
            if folded in names:
                raise RewriteError(f"MP4 metadata keys collide after rewrite: {path.name}")
            names.add(folded)
            if name_hits or value_hits:
                if not new_name or "=" in new_name or "\0" in new_name + new_value:
                    raise RewriteError(f"Unsupported replacement in MP4 metadata: {path.name}")
                replacements[name] = (new_name, new_value)
                total += sum(name_hits.values()) + sum(value_hits.values())
        for name, (new_name, _) in replacements.items():
            if name.casefold() != new_name.casefold():
                options.extend((opt, f"{name}="))
        for name, value in replacements.values():
            options.extend((opt, f"{name}={value}"))
    return options, total


def inspect_or_stage_file(path: Path, plan: ReplacementPlan, destination: Path | None = None) -> int:
    header = read_prefix(path)
    if header[4:8] == b"ftyp":
        options, count = mp4_metadata(path, plan)
        if destination is not None and count:
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg is None:
                raise RewriteError("ffmpeg is required to rewrite managed MP4 metadata")
            args = [ffmpeg, "-v", "error", "-y", "-i", str(path), "-map", "0", "-c", "copy",
                    "-movflags", "use_metadata_tags", *options, "-f", "mp4", str(destination)]
            if subprocess.run(args, capture_output=True, check=False).returncode:
                raise RewriteError(f"Could not rewrite MP4 metadata: {path.name}")
        return count

    if header.startswith((PNG_HEADER, JPEG_HEADER)) or path.suffix.lower() in TEXT_SUFFIXES:
        data, times = _read_bytes_preserving_times(path)
        rewritten, count = rewrite_payload_bytes(data, path, plan)
        if destination is not None and count:
            destination.write_bytes(rewritten)
            _restore_file_times(destination, times)
        return count
    # A managed JSON/text object can have only a hash for its filename.
    if header and all(byte in b"\t\n\r" or 32 <= byte < 127 or byte >= 128 for byte in header):
        with path.open("rb") as handle:
            prefix = handle.read(4096)
        if _database_value_text(prefix) is not None and raw_match(path, plan):
            data, times = _read_bytes_preserving_times(path)
            decoded = _database_value_text(data)
            if decoded is not None:
                rewritten, counts = rewrite_structured_text(decoded[0], plan)
                if counts and destination is not None:
                    destination.write_bytes(rewritten.encode("utf-8"))
                    _restore_file_times(destination, times)
                return sum(counts.values())
    return 0


def scan_managed_payload(path: Path, plan: ReplacementPlan) -> ScanReport:
    report = ScanReport()
    for member in payload_members(path):
        report.add(str(path), inspect_or_stage_file(member, plan))
    return report


def compat_paths(connection: sqlite3.Connection, database: Path, storage_id: int, data_dir: Path) -> list[Path]:
    root = database.parent / "objects" / "media"
    paths = set()
    for (raw,) in connection.execute(
        "SELECT file_path FROM media_items WHERE storage_object_id=?", (storage_id,)
    ):
        path = Path(raw).expanduser()
        if path.parts and path.parts[0] == "@data":
            path = data_dir.joinpath(*path.parts[1:])
        elif not path.is_absolute():
            path = database.parent / path
        if not path.is_relative_to(root) or path.parent.resolve() != path.parent:
            raise RewriteError("Managed media has a compatibility path outside its library")
        paths.add(path)
    return sorted(paths)


def relink(path: Path, destination: Path) -> None:
    if path.exists() and path.samefile(destination):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".rewrite-link-", dir=path.parent) as directory:
        link = Path(directory) / "link"
        if destination.is_dir():
            link.symlink_to(destination, target_is_directory=True)
        else:
            try:
                os.link(destination, link)
            except OSError:
                link.symlink_to(destination)
        os.replace(link, path)
        sync_directory(path.parent)


def remove_payload(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def recovery_path(database: Path) -> Path:
    return database.with_name(f".{database.name}.prompt-rewrite.json")


def recover_managed_update(database: Path, data_dir: Path) -> None:
    receipt = recovery_path(database)
    if not receipt.exists():
        return
    if receipt.is_symlink():
        raise RewriteError("Managed rewrite receipt is a symlink")
    old_key, new_key, created = json.loads(receipt.read_text())
    old = managed_path(database, old_key)
    new = managed_path(database, new_key)
    with closing(sqlite3.connect(database)) as connection:
        old_row = connection.execute(
            "SELECT id FROM storage_objects WHERE object_key=?", (old_key,)
        ).fetchone()
        new_row = connection.execute(
            "SELECT id FROM storage_objects WHERE object_key=?", (new_key,)
        ).fetchone()
        if old_row is not None:
            if created and new_row is None:
                remove_payload(new)
        else:
            if new_row is None or not new.exists():
                raise RewriteError("Managed rewrite receipt has no valid destination")
            for path in compat_paths(connection, database, new_row[0], data_dir):
                relink(path, new)
            remove_payload(old)
            sync_directory(old.parent)
    receipt.unlink()
    sync_directory(receipt.parent)


def sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def rekey_managed_object(
    obj: ManagedObject, staged: Path, data_dir: Path
) -> None:
    digest = _payload_hash(staged)
    new_key = object_key(digest)
    destination = managed_path(obj.database, new_key)
    if destination == obj.path:
        raise RewriteError("Managed rewrite produced the original hash")
    if destination.exists() and _payload_hash(destination) != digest:
        raise RewriteError(f"Managed destination hash mismatch: {digest}")
    created = not destination.exists()
    size = _payload_size(staged)
    receipt = recovery_path(obj.database)
    with closing(sqlite3.connect(obj.database, timeout=1)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "media_sidecars" in tables and connection.execute(
            "SELECT 1 FROM media_sidecars WHERE storage_object_id=? LIMIT 1", (obj.storage_id,)
        ).fetchone():
            raise RewriteError("Matched object is used as an opaque companion; it cannot be rewritten safely")
        compat_paths(connection, obj.database, obj.storage_id, data_dir)
        target = connection.execute(
            "SELECT id FROM storage_objects WHERE object_key=?", (new_key,)
        ).fetchone()
        if target:
            compat_paths(connection, obj.database, target[0], data_dir)
        with tempfile.NamedTemporaryFile(mode="w", dir=receipt.parent, delete=False) as handle:
            receipt_temp = Path(handle.name)
            json.dump([obj.key, new_key, created], handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(receipt_temp, receipt)
        sync_directory(receipt.parent)
        if created:
            destination.parent.mkdir(parents=True, exist_ok=True)
            # The receipt lets the next apply finish cleanup after either side of the commit.
            for member in payload_members(staged):
                with member.open("r+b") as handle:  # Windows only flushes writable handles.
                    os.fsync(handle.fileno())
            os.replace(staged, destination)
            for directory in (destination.parent, destination.parent.parent, destination.parent.parent.parent):
                sync_directory(directory)
        if target:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(storage_objects)")}
            if {"state", "deleted_at"}.issubset(columns):
                connection.execute(
                    "UPDATE storage_objects SET state='available', deleted_at=NULL WHERE id=?",
                    (target[0],),
                )
            connection.execute(
                "UPDATE media_items SET storage_object_id=?, file_hash=?, file_size=? WHERE storage_object_id=?",
                (target[0], digest, size, obj.storage_id),
            )
            connection.execute("DELETE FROM storage_objects WHERE id=?", (obj.storage_id,))
        else:
            connection.execute(
                "UPDATE storage_objects SET object_key=?, expected_hash=?, file_size=?, verified_at=? WHERE id=?",
                (new_key, digest, size, datetime.now(timezone.utc).replace(tzinfo=None), obj.storage_id),
            )
            connection.execute(
                "UPDATE media_items SET file_hash=?, file_size=? WHERE storage_object_id=?",
                (digest, size, obj.storage_id),
            )
    recover_managed_update(obj.database, data_dir)


def rewrite_managed_object(obj: ManagedObject, data_dir: Path, plan: ReplacementPlan) -> None:
    if _payload_hash(obj.path) != Path(obj.key).name:
        raise RewriteError(f"Managed source hash mismatch: {obj.path.name}")
    with tempfile.TemporaryDirectory(prefix=".prompt-rewrite-", dir=obj.path.parent) as directory:
        staged = Path(directory) / "staged"
        if obj.path.is_dir():
            staged.mkdir()
            for member in obj.path.rglob("*"):
                if member.is_dir():
                    (staged / member.relative_to(obj.path)).mkdir(parents=True, exist_ok=True)
        for member in payload_members(obj.path):
            output = staged / member.relative_to(obj.path) if obj.path.is_dir() else staged
            count = inspect_or_stage_file(member, plan, output)
            if not count:
                shutil.copy2(member, output)
        if scan_managed_payload(staged, plan).occurrences:
            raise RewriteError(f"Remaining metadata match in staged object: {obj.path.name}")
        rekey_managed_object(obj, staged, data_dir)


def require_stopped(data_dir: Path, sandbox_dir: Path | None, sandbox_port: int | None) -> None:
    ports = set()
    if sandbox_dir is not None and sandbox_dir.expanduser().resolve() == data_dir and sandbox_port:
        ports.add(sandbox_port)
    fork = data_dir / ".fork.json"
    if fork.is_file():
        ports.add(int(json.loads(fork.read_text())["server_port"]))
    env_port = os.environ.get("STIMMA_BACKEND_PORT")
    if env_port:
        ports.add(int(env_port))
    for port in ports:
        for host in ("127.0.0.1", "::1"):
            try:
                connection = socket.create_connection((host, port), timeout=0.2)
            except OSError:
                continue
            connection.close()
            raise RewriteError("Stop Stimma before applying the rewrite (backend port is open)")
    if sys.platform.startswith("linux"):
        for process in Path("/proc").iterdir():
            if not process.name.isdigit() or int(process.name) == os.getpid():
                continue
            try:
                for descriptor in (process / "fd").iterdir():
                    try:
                        name = Path(os.readlink(descriptor).removesuffix(" (deleted)"))
                    except OSError:
                        continue
                    if name.is_relative_to(data_dir) and (
                        name.name.endswith((".db-wal", ".db-shm", ".sqlite-wal", ".sqlite-shm"))
                        or name.suffix in SQLITE_SUFFIXES
                        or name.name in {"LOCK", "app.log", "backend.log"}
                    ):
                        raise RewriteError("Stop Stimma before applying the rewrite (install file is open)")
            except OSError:
                pass
    elif sys.platform == "darwin" and shutil.which("lsof"):
        opened = subprocess.run(["lsof", "-Fn", "+D", str(data_dir)], capture_output=True, check=False)
        if any(
            line.startswith(b"n") and line.endswith((b".db", b".db-wal", b".db-shm", b".sqlite", b"app.log", b"backend.log"))
            for line in opened.stdout.splitlines()
        ):
            raise RewriteError("Stop Stimma before applying the rewrite (install file is open)")
    for lock in (data_dir / "electron-userdata" / "SingletonLock", data_dir / "SingletonLock"):
        if lock.is_symlink():
            try:
                pid = int(os.readlink(lock).rsplit("-", 1)[1])
                if pid > 0:
                    os.kill(pid, 0)
            except (ProcessLookupError, IndexError, ValueError):
                continue
            except PermissionError:
                pass
            else:
                if pid <= 0:
                    continue
            raise RewriteError("Stop Stimma before applying the rewrite (Electron is running)")


def run_rewrite(
    data_dir: Path,
    plan: ReplacementPlan,
    *,
    apply: bool,
    cache_dir: Path | None = None,
    backup_dir: Path | None = None,
    console: Console | None = None,
    workers: int = DEFAULT_SCAN_WORKERS,
) -> RewriteSummary:
    console = console or Console()
    data_dir = data_dir.expanduser().resolve()
    cache_dir = cache_dir.expanduser().resolve() if cache_dir else None
    databases = discover_databases(data_dir)
    if not databases:
        raise RewriteError("No profile databases found")
    if workers < 1:
        raise RewriteError("--workers must be at least 1")
    if backup_dir is not None:
        backup_dir = backup_dir.expanduser().resolve()
        if any(backup_dir.is_relative_to(root) for root in (data_dir, cache_dir) if root is not None):
            raise RewriteError("--backup-dir must be outside the install and cache")
        if backup_dir.exists() and any(backup_dir.iterdir()):
            raise RewriteError("--backup-dir must be new or empty")
    if apply:
        assert_databases_writable(databases)
        for database in databases:
            recover_managed_update(database, data_dir)
    elif any(recovery_path(db).exists() for db in databases):
        raise RewriteError("A managed update was interrupted. Apply again to recover it")

    objects = managed_objects([db for db in databases if db.name == "stimma_v1.db"])
    jobs = [
        *(ScanJob("database", db, f"Scanning {db.name}") for db in databases),
        *(ScanJob("file", obj.path, f"Scanning {obj.path.name}") for obj in objects),
    ]
    summary = RewriteSummary()
    with _new_progress(console) as progress:
        task = progress.add_task("Scanning SQLite and managed objects", total=len(jobs))
        _parallel_scan_jobs(jobs, plan, workers=workers, progress=progress, task_id=task, summary=summary)
    if not apply:
        return summary

    matching_paths = {Path(item.location) for item in summary.file_report.locations}
    matches = [obj for obj in objects if obj.path in matching_paths]
    if backup_dir is not None:
        backup_databases(databases, data_dir=data_dir, backup_dir=backup_dir)
        backup_files(matching_paths, data_dir=data_dir, backup_dir=backup_dir)
    advance = _new_progress(console)
    with advance:
        task = advance.add_task("Rewriting SQLite and matching objects", total=len(databases) + len(matches))
        for database in databases:
            rewrite_database(database, plan, vacuum=False)
            advance.advance(task)
        for obj in matches:
            rewrite_managed_object(obj, data_dir, plan)
            advance.advance(task)
    if cache_dir is not None:
        for name in ("generation-transfers", "provider-assets", "drag_snapshots"):
            remove_payload(cache_dir / name)

    _phase(console, "Verifying SQLite search, database bytes, and managed metadata.")
    for database in databases:
        vacuum_database(database)
        verify_database(database, plan)
    # Unchanged objects have already been checked by the read-only pass.
    return summary


def _print_summary(console: Console, summary: RewriteSummary, *, apply: bool) -> None:
    table = Table(title="Prompt history rewrite" if apply else "Prompt history rewrite dry run")
    table.add_column("Surface")
    table.add_column("Location")
    table.add_column("Values", justify="right")
    table.add_column("Occurrences", justify="right")
    for surface, report in (
        ("database", summary.database_report),
        ("file/media", summary.file_report),
    ):
        for item in report.locations:
            table.add_row(surface, item.location, str(item.values), str(item.occurrences))
    if not summary.occurrences:
        table.add_row("—", "No matches", "0", "0")
    console.print(table)
    verb = "Replaced" if apply else "Would replace"
    console.print(f"{verb} [bold]{summary.occurrences}[/bold] occurrences.")
    warnings = sorted(set(summary.database_report.errors + summary.file_report.errors))
    if warnings:
        console.print(
            f"[yellow]Skipped {len(warnings)} unreadable/corrupt file"
            f"{'s' if len(warnings) != 1 else ''}:[/yellow]"
        )
        for warning in warnings[:20]:
            console.print(f"  [yellow]•[/yellow] {warning}")
        if len(warnings) > 20:
            console.print(f"  … and {len(warnings) - 20} more")
    if apply:
        if warnings:
            console.print(
                "[yellow]Final verification passed for every readable surface; "
                "skipped corrupt files could not be verified.[/yellow]"
            )
        else:
            console.print(
                "[green]Final verification passed: zero target terms remain in scanned surfaces.[/green]"
            )
    else:
        console.print("Dry run only. Re-run with --apply --yes to perform the rewrite.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rewrite sandbox SQLite and prompt metadata in managed media.",
        allow_abbrev=False
    )
    parser.add_argument("--data-dir", type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--cache-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--sandbox-port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--sandbox-data-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--replace", nargs=2, action="append", metavar=("OLD", "NEW"), required=True,
        help="Literal replacement pair; repeat for multiple terms",
    )
    parser.add_argument("--ignore-case", action="store_true", help="Match OLD terms case-insensitively")
    parser.add_argument("--apply", action="store_true", help="Perform the rewrite (default: dry run)")
    parser.add_argument("--yes", action="store_true", help="Confirm the destructive apply operation")
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_SCAN_WORKERS,
        help=f"Parallel read-only scan workers (default: {DEFAULT_SCAN_WORKERS})",
    )
    parser.add_argument(
        "--no-external-media", action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--backup-dir", type=Path,
        help="Optional rollback copy; it intentionally retains the original terms",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console(stderr=True)
    if args.apply and not args.yes:
        parser.error("--apply requires --yes")
    if not args.apply and args.backup_dir:
        parser.error("--backup-dir is only valid with --apply")
    try:
        plan = ReplacementPlan(
            [Rule(old, new) for old, new in args.replace],
            ignore_case=args.ignore_case,
        )
        data_dir = args.data_dir.expanduser().resolve()
        rewrite_options = {
            "apply": args.apply, "cache_dir": args.cache_dir, "backup_dir": args.backup_dir,
            "console": console, "workers": args.workers,
        }
        if args.apply:
            lock = data_dir / ".prompt-rewrite.lock"
            if not data_dir.is_dir() or lock.is_symlink():
                raise RewriteError("Invalid Stimma data directory or lock")
            with FileLock(lock, timeout=0):
                require_stopped(data_dir, args.sandbox_data_dir, args.sandbox_port)
                summary = run_rewrite(data_dir, plan, **rewrite_options)
        else:
            summary = run_rewrite(data_dir, plan, **rewrite_options)
        _print_summary(console, summary, apply=args.apply)
        return 0
    except Timeout:
        console.print("A prompt rewrite is already running for this install")
        return 1
    except (OSError, RewriteError, sqlite3.Error, ValueError, zlib.error) as exc:
        console.print("Rewrite failed:", str(exc), markup=False, highlight=False)
        return 1


if __name__ == "__main__":
    sys.exit(main())
