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
import atexit
import codecs
import concurrent.futures
import functools
import hashlib
import json
import mmap
import multiprocessing
import os
import re
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unicodedata
import zlib
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

import piexif
import yaml
from filelock import FileLock, Timeout
from rich.console import Console
from rich.markup import escape as rich_escape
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
    "id", "cache_path", "external_path", "file_format", "file_hash", "file_path",
    "fingerprint", "folder_path", "locator", "locked_output_folder", "mime_type",
    "namespace", "object_key", "output_folder", "slug", "source_file_path",
    "state_locator", "storage_object_key", "thumbnail_paths", "version_num",
}
PATH_BASENAME_COLUMNS = frozenset({
    ("media_items", "file_path"),
    ("storage_objects", "external_path"),
})
STRUCTURAL_COLUMN_SUFFIXES = (
    "_hash", "_id", "_ids", "_key", "_locator", "_path", "_slug", "_uid",
)
STRUCTURAL_TABLE_COLUMNS = {
    ("agent_timers", "end_reason"),
    ("asset_markers", "source"),
    ("asset_migration_map", "status"),
    ("asset_migration_state", "phase"),
    ("asset_migration_state", "report_digest"),
    ("asset_snapshots", "owner_kind"),
    ("asset_snapshots", "role"),
    ("assets", "asset_type"),
    ("assets", "origin_type"),
    ("assets", "state"),
    ("cached_provider_tools", "task_type"),
    ("cached_provider_tools", "task_types"),
    ("chat_items", "item_type"),
    ("chat_items", "show_role"),
    ("chats", "scope_kind"),
    ("contact_sheet_reviews", "author_kind"),
    ("contact_sheet_reviews", "kind"),
    ("delete_operation_items", "sidecar_objects"),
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
    ("media_elements", "carrier"),
    ("media_items", "clip_status"),
    ("media_items", "face_detection_status"),
    ("media_items", "metadata_status"),
    ("media_items", "speech_status"),
    ("media_lineage", "relationship_type"),
    ("media_lineage", "task_type"),
    ("media_markers", "source"),
    ("media_owners", "role"),
    ("media_owners", "root_kind"),
    ("media_sidecars", "format"),
    ("media_speech", "engine"),
    ("media_speech", "engine_version"),
    ("media_speech", "language"),
    ("media_speech", "outcome"),
    ("media_speech", "words_from"),
    ("pinned_tools", "task_type"),
    ("pinned_tools", "task_types"),
    ("postprocessing_chain_runs", "status"),
    ("runtime_inputs", "kind"),
    ("runtime_inputs", "state"),
    ("runtime_intents", "state"),
    ("runtime_jobs", "decision"),
    ("runtime_jobs", "state"),
    ("runtime_jobs", "tool_name"),
    ("runtime_pauses", "kind"),
    ("runtime_pauses", "state"),
    ("runtime_pauses", "tool_name"),
    ("runtime_sessions", "binding"),
    ("runtime_sessions", "driver"),
    ("runtime_sessions", "fork_source"),
    ("runtime_sessions", "last_anchor"),
    ("runtime_sessions", "model"),
    ("runtime_sessions", "state"),
    ("runtime_sessions", "transcript_files"),
    ("runtime_sessions", "transcript_revision"),
    ("storage_objects", "kind"),
    ("storage_objects", "state"),
    ("task_defaults", "scope"),
    ("task_defaults", "task_type"),
    ("tools", "task_type"),
    ("user_tools", "task_types"),
    ("working_documents", "editor_type"),
}
RUNTIME_JSON_TEXT_KEYS = {
    ("chats", "scope_state"): ("seed",),
    ("runtime_inputs", "payload"): ("message_text", "text"),
}
RUNTIME_ARGS_COLUMNS = frozenset({
    ("runtime_jobs", "args_json"),
    ("runtime_pauses", "args_json"),
})
RUNTIME_JSON_COLUMNS = frozenset({
    *RUNTIME_JSON_TEXT_KEYS,
    ("runtime_jobs", "receipt"),
    *RUNTIME_ARGS_COLUMNS,
})
_RUNTIME_ARGS_PROTECTED_KEYS = frozenset({
    # Paths / files / URLs
    "directory", "file_path", "folder", "folder_path", "image_path",
    "image_paths", "input_images", "mask_path", "media_path", "media_paths",
    "output_folder", "path", "paths", "reference_images", "script_path",
    "source_file_path", "url", "urls", "workspace_files",
    # Shell commands (can contain paths/executables)
    "cmd", "command", "shell",
    # Runtime control / tool / enum / identifier fields
    "action", "args_hash", "asset_id", "binding", "chat_id", "checkpoint",
    "ckpt_name", "collection_id", "decision", "driver", "file_format",
    "fingerprint", "format", "full_tool_id", "hash", "id", "intent_id",
    "job_id", "key", "kind", "lora", "lora_name", "loras", "media_id",
    "mime_type", "mode", "model", "model_slug", "operation", "preset_id",
    "project_id", "role", "sampler", "sampler_name", "scheduler", "scope",
    "section_id", "slug", "sort_by", "state", "status", "tool_id",
    "tool_name", "tool_use_id", "type", "uid", "unet_name", "vae_name",
})
COLUMN_ROW_FILTERS = {
    (
        "runtime_jobs",
        "args_json",
    ): "state IN ('done', 'failed', 'cancelled', 'interrupted', 'outcome_unknown', 'refused')",
    ("runtime_pauses", "args_json"): "state = 'resolved'",
}
NON_TEXT_COLUMN_TYPE_TOKENS = (
    "DATE", "TIME", "INT", "REAL", "FLOA", "DOUB", "NUM", "DEC", "BOOL",
)
PNG_TRAILING_DATA = b"__stimma_png_trailing_data__"
_PNG_METADATA_CHUNKS = frozenset({b"tEXt", b"zTXt", b"iTXt", b"eXIf"})
_MP4_SCAN_MAX_BOX_BYTES = 16 * 1024 * 1024
DEFAULT_SCAN_WORKERS = min(32, max(4, (os.cpu_count() or 4) + 4))


class RewriteError(RuntimeError):
    """A safety or verification failure."""


class JsonKeyCollisionError(RewriteError):
    pass


@dataclass(frozen=True)
class Rule:
    old: str
    new: str


_EXTRA_DASH_VARIANT_CHARS = frozenset({
    "\u2212",  # MINUS SIGN (Sm)
    "\U00010d6e",  # GARAY HYPHEN (Unicode 16.0 Pd; included explicitly for older unicodedata)
})
_UNICODE_TABLES: tuple[
    frozenset[str],
    dict[int, str],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
] | None = None
_JSON_ALL_ESCAPES_RE = re.compile(
    r'\\\\|\\(["/bfnrt])|\\u([dD][89aAbB][0-9a-fA-F]{2})\\u([dD][cCdDeEfF][0-9a-fA-F]{2})|\\u([0-9a-fA-F]{4})'
)
_JSON_U_ONLY_ESCAPES_RE = re.compile(
    r"\\\\|\\u([dD][89aAbB][0-9a-fA-F]{2})\\u([dD][cCdDeEfF][0-9a-fA-F]{2})|\\u([0-9a-fA-F]{4})"
)
_JSON_SIMPLE_ESCAPES = {
    '"': '"',
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _get_unicode_tables() -> tuple[
    frozenset[str],
    dict[int, str],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
]:
    """Lazily build dash folding, reverse canonical/NFKD, and IGNORECASE tables from unicodedata."""
    global _UNICODE_TABLES
    if _UNICODE_TABLES is not None:
        return _UNICODE_TABLES

    dash_chars: set[str] = set(_EXTRA_DASH_VARIANT_CHARS)
    reverse_map: dict[str, list[str]] = defaultdict(list)
    ic_sets: dict[str, set[str]] = defaultdict(set)

    for cp in range(0x0000, 0x110000):
        ch = chr(cp)
        cat = unicodedata.category(ch)
        if cat in ("Cn", "Cs", "Co"):
            continue
        is_dash = (cat == "Pd" and cp != 0x002D) or ch in _EXTRA_DASH_VARIANT_CHARS
        if is_dash:
            dash_chars.add(ch)
        if cp >= 0x0080:
            nfkc = unicodedata.normalize("NFKC", ch)
            nfkd = unicodedata.normalize("NFKD", ch)
            if is_dash or nfkc != ch or nfkd != ch:
                targets = set(nfkc) | set(nfkd)
                if is_dash:
                    targets.add("-")
                for target in targets:
                    if target != ch:
                        reverse_map[target].append(ch)
        lo = ch.lower()
        up = ch.upper()
        cf = ch.casefold()
        if lo != ch or up != ch or (len(cf) == 1 and cf != ch):
            members = {ch}
            if len(lo) == 1:
                members.add(lo)
            elif len(lo) > 1 and re.fullmatch(re.escape(ch), lo[0], re.IGNORECASE):
                members.add(lo[0])
            if len(up) == 1:
                members.add(up)
                ul = up.lower()
                if len(ul) == 1:
                    members.add(ul)
            if len(cf) == 1:
                members.add(cf)
            if len(members) > 1:
                for member in members:
                    ic_sets[member].update(members)

    # Transitive closure so multi-hop IGNORECASE groups (e.g. İ <-> i <-> I <-> ı) merge.
    ic_closed: dict[str, tuple[str, ...]] = {}
    visited_ic: set[str] = set()
    for seed in ic_sets:
        if seed in visited_ic:
            continue
        component: set[str] = set()
        stack = [seed]
        while stack:
            cur = stack.pop()
            if cur in component:
                continue
            component.add(cur)
            for nxt in ic_sets.get(cur, ()):
                if nxt not in component:
                    stack.append(nxt)
        visited_ic.update(component)
        frozen_comp = tuple(sorted(component))
        for member in component:
            ic_closed[member] = frozen_comp

    for extra_dash in _EXTRA_DASH_VARIANT_CHARS:
        if extra_dash not in reverse_map["-"]:
            reverse_map["-"].append(extra_dash)

    frozen_dashes = frozenset(dash_chars)
    dash_table = str.maketrans({ch: "-" for ch in frozen_dashes})
    frozen_reverse = {k: tuple(v) for k, v in reverse_map.items()}
    _UNICODE_TABLES = (frozen_dashes, dash_table, frozen_reverse, ic_closed)
    return _UNICODE_TABLES


def _canonicalize_for_match(text: str) -> str:
    """Apply NFKC compatibility normalization and fold Unicode dash/hyphen variants to ASCII '-'."""
    if text.isascii():
        return text
    dash_table = _get_unicode_tables()[1]
    return unicodedata.normalize("NFKC", text).translate(dash_table)


def _is_nfkc_continuation(ch: str) -> bool:
    """Return True if ch may compose or reorder with a preceding character under NFKC."""
    if ch.isascii():
        return False
    if unicodedata.combining(ch) != 0:
        return True
    if unicodedata.category(ch) in ("Mn", "Mc", "Me"):
        return True
    cp = ord(ch)
    if 0x1160 <= cp <= 0x11FF:
        return True
    decomposed = unicodedata.normalize("NFKD", ch)
    if decomposed:
        first = decomposed[0]
        if (
            unicodedata.combining(first) != 0
            or unicodedata.category(first) in ("Mn", "Mc", "Me")
            or 0x1160 <= ord(first) <= 0x11FF
        ):
            return True
    return False


def _canonicalize_with_spans(
    text: str,
) -> tuple[str, list[tuple[int, int, int, int]] | None]:
    """Return (canonical_text, segments) where segments map (orig_start, orig_end, canon_start, canon_end).

    Returns segments=None when canonical_text has exact 1:1 character index alignment with text.
    """
    if text.isascii():
        return text, None
    dash_table = _get_unicode_tables()[1]
    if unicodedata.is_normalized("NFKC", text):
        return text.translate(dash_table), None

    segments: list[tuple[int, int, int, int]] = []
    parts: list[str] = []
    n = len(text)
    i = 0
    c_pos = 0
    while i < n:
        j = i + 1
        while j < n and _is_nfkc_continuation(text[j]):
            j += 1
        # Split into the finest NFKC-independent sub-segments so unmatched trailing
        # combining marks (e.g. U+2014 + U+0315 + U+0300) stay in their own segment
        # and retain their original order verbatim.
        sub_i = i
        while sub_i < j:
            rem = text[sub_i:j]
            rem_c = _canonicalize_for_match(rem)
            sub_j = j
            if len(rem) > 1:
                for k in range(1, len(rem)):
                    left_c = _canonicalize_for_match(rem[:k])
                    right_c = _canonicalize_for_match(rem[k:])
                    if left_c + right_c == rem_c:
                        sub_j = sub_i + k
                        rem_c = left_c
                        break
            c_end = c_pos + len(rem_c)
            segments.append((sub_i, sub_j, c_pos, c_end))
            parts.append(rem_c)
            c_pos = c_end
            sub_i = sub_j
        i = j

    canon = "".join(parts)
    full_canon = _canonicalize_for_match(text)
    if canon != full_canon:
        return full_canon, [(0, n, 0, len(full_canon))]
    return canon, segments


def _canonical_span_to_original(
    segments: list[tuple[int, int, int, int]] | None,
    c_start: int,
    c_end: int,
    *,
    text: str | None = None,
    canon: str | None = None,
    start_seg_idx: int = 0,
) -> tuple[int, int, int]:
    """Map [c_start, c_end) in canonical text to (orig_start, orig_end, next_seg_idx)."""
    if segments is None:
        return c_start, c_end, 0
    num_segs = len(segments)
    idx = start_seg_idx
    while idx < num_segs and segments[idx][3] <= c_start:
        idx += 1
    first_idx = idx
    o_start: int | None = None
    o_end = 0
    matched_segs: list[tuple[int, int, int, int]] = []
    scan = idx
    while scan < num_segs and segments[scan][2] < c_end:
        seg = segments[scan]
        matched_segs.append(seg)
        if o_start is None:
            o_start = seg[0]
        o_end = seg[1]
        scan += 1
    if o_start is None:
        return 0, 0, first_idx
    # Refine start/end within partially-matched multi-char clusters using provenance.
    if text is not None and canon is not None and matched_segs:
        dash_table = _get_unicode_tables()[1]
        first = matched_segs[0]
        if first[1] - first[0] > 1 and (c_start > first[2] or c_end < first[3]):
            prov = _cluster_provenance(text[first[0]:first[1]], dash_table)
            if "".join(ch for ch, _ in prov) == canon[first[2]:first[3]]:
                rel0 = max(first[2], c_start) - first[2]
                rel1 = min(first[3], c_end) - first[2]
                claimed = {oi for i in range(rel0, rel1) for oi, _sub in prov[i][1]}
                if claimed:
                    o_start = first[0] + min(claimed)
                    if len(matched_segs) == 1:
                        o_end = first[0] + max(claimed) + 1
        if len(matched_segs) > 1:
            last = matched_segs[-1]
            if last[1] - last[0] > 1 and c_end < last[3]:
                prov = _cluster_provenance(text[last[0]:last[1]], dash_table)
                if "".join(ch for ch, _ in prov) == canon[last[2]:last[3]]:
                    rel1 = min(last[3], c_end) - last[2]
                    claimed = {oi for i in range(0, rel1) for oi, _sub in prov[i][1]}
                    if claimed:
                        o_end = last[0] + max(claimed) + 1
    return o_start, o_end, first_idx


def _cluster_provenance(
    seg_orig: str, dash_table: dict[int, str]
) -> list[tuple[str, set[tuple[int, int]]]]:
    """Map each canonical char of seg_orig to {(orig_idx, nfkd_sub_idx), ...} that produced it."""
    items: list[tuple[str, tuple[int, int]]] = []
    for orig_idx, ch in enumerate(seg_orig):
        for sub_idx, decomposed_ch in enumerate(unicodedata.normalize("NFKD", ch)):
            items.append((decomposed_ch, (orig_idx, sub_idx)))

    n = len(items)
    i = 0
    while i < n:
        if unicodedata.combining(items[i][0]) == 0:
            i += 1
            continue
        j = i + 1
        while j < n and unicodedata.combining(items[j][0]) != 0:
            j += 1
        items[i:j] = sorted(items[i:j], key=lambda pair: unicodedata.combining(pair[0]))
        i = j

    out: list[tuple[str, set[tuple[int, int]]]] = []
    starter_idx: int | None = None
    last_ccc = -1
    for ch, piece_id in items:
        ccc = unicodedata.combining(ch)
        if starter_idx is not None and (last_ccc < ccc or last_ccc == -1):
            composed = unicodedata.normalize("NFC", out[starter_idx][0] + ch)
            if len(composed) == 1:
                out[starter_idx] = (composed, out[starter_idx][1] | {piece_id})
                continue
        if ccc == 0:
            starter_idx = len(out)
            last_ccc = -1
        else:
            last_ccc = ccc
        out.append((ch, {piece_id}))

    return [(ch.translate(dash_table), prov) for ch, prov in out]


def _rewrite_partial_cluster(
    seg_orig: str,
    seg_canon: str,
    c0: int,
    c1: int,
    overlapping: Sequence[tuple[int, int, int, str]],
) -> tuple[str, set[int]] | None:
    """Apply matches overlapping a cluster while keeping untouched original chars/marks intact."""
    dash_table = _get_unicode_tables()[1]
    prov = _cluster_provenance(seg_orig, dash_table)
    if "".join(ch for ch, _ in prov) != seg_canon:
        return None

    repl_at_piece: dict[tuple[int, int], str] = {}
    append_after: list[str] = []
    dropped_pieces: set[tuple[int, int]] = set()
    emitted: set[int] = set()
    matched_c_indices: set[int] = set()
    for match_idx, m_start, m_end, replacement in overlapping:
        rel_start = max(c0, m_start) - c0
        rel_end = min(c1, m_end) - c0
        claimed: set[tuple[int, int]] = set()
        for idx in range(rel_start, rel_end):
            claimed.update(prov[idx][1])
            matched_c_indices.add(idx)
        if not claimed or (claimed & dropped_pieces):
            return None
        dropped_pieces.update(claimed)
        if m_start >= c0:
            if m_end <= c1:
                repl_at_piece[min(claimed)] = replacement
            else:
                append_after.append(replacement)
            emitted.add(match_idx)

    for idx in range(len(prov)):
        if idx not in matched_c_indices and (prov[idx][1] & dropped_pieces):
            return None

    pieces: list[str] = []
    for orig_idx, ch in enumerate(seg_orig):
        nfkd_str = unicodedata.normalize("NFKD", ch)
        piece_ids = [(orig_idx, sub_idx) for sub_idx in range(len(nfkd_str))]
        if not any(pid in dropped_pieces for pid in piece_ids):
            pieces.append(ch)
            continue
        for sub_idx, nfkd_ch in enumerate(nfkd_str):
            pid = (orig_idx, sub_idx)
            if pid in repl_at_piece:
                pieces.append(repl_at_piece[pid])
            elif pid not in dropped_pieces:
                pieces.append(nfkd_ch)
    pieces.extend(append_after)
    return "".join(pieces), emitted


def _apply_canonical_replacements(
    text: str,
    canon: str,
    segments: list[tuple[int, int, int, int]] | None,
    matches: Sequence[tuple[int, int, str]],
) -> str:
    """Apply canonical-index replacements onto text while preserving untouched characters verbatim."""
    if segments is None:
        out: list[str] = []
        last = 0
        for m_start, m_end, replacement in matches:
            out.append(text[last:m_start])
            out.append(replacement)
            last = m_end
        out.append(text[last:])
        return "".join(out)

    out: list[str] = []
    emitted_matches: set[int] = set()
    m_cursor = 0
    num_matches = len(matches)
    batch_o0: int | None = None
    batch_o1 = 0

    def _flush_batch() -> None:
        nonlocal batch_o0
        if batch_o0 is not None:
            out.append(text[batch_o0:batch_o1])
            batch_o0 = None

    for o0, o1, c0, c1 in segments:
        while m_cursor < num_matches and matches[m_cursor][1] <= c0:
            m_cursor += 1
        overlapping: list[tuple[int, int, int, str]] = []
        scan = m_cursor
        while scan < num_matches and matches[scan][0] < c1:
            m_start, m_end, replacement = matches[scan]
            overlapping.append((scan, m_start, m_end, replacement))
            scan += 1

        if not overlapping:
            if batch_o0 is None:
                batch_o0 = o0
                batch_o1 = o1
            elif batch_o1 == o0:
                batch_o1 = o1
            else:
                out.append(text[batch_o0:batch_o1])
                batch_o0 = o0
                batch_o1 = o1
            continue

        _flush_batch()
        if len(overlapping) == 1 and overlapping[0][1] <= c0 and overlapping[0][2] >= c1:
            match_idx, _m_start, _m_end, replacement = overlapping[0]
            if match_idx not in emitted_matches:
                out.append(replacement)
                emitted_matches.add(match_idx)
            continue

        cluster_result = _rewrite_partial_cluster(
            text[o0:o1], canon[c0:c1], c0, c1, overlapping
        )
        if cluster_result is not None:
            rewritten_seg, newly_emitted = cluster_result
            out.append(rewritten_seg)
            emitted_matches.update(newly_emitted)
            continue

        # Fallback for 1-to-many single-character splits (e.g. matching 'i' inside 'ﬁ'):
        pos_c = c0
        for match_idx, m_start, m_end, replacement in overlapping:
            clamped_start = max(c0, m_start)
            clamped_end = min(c1, m_end)
            if clamped_start > pos_c:
                out.append(canon[pos_c:clamped_start])
            if match_idx not in emitted_matches:
                out.append(replacement)
                emitted_matches.add(match_idx)
            pos_c = max(pos_c, clamped_end)
        if pos_c < c1:
            out.append(canon[pos_c:c1])

    _flush_batch()
    return "".join(out)


def _unescape_json_escapes_with_map(
    text: str,
    *,
    include_control_escapes: bool = True,
    leading_bs_parity: int = 0,
) -> tuple[str, list[int], list[int]]:
    """Decode JSON escapes while preserving escaped backslashes and tracking source char spans."""
    regex = _JSON_ALL_ESCAPES_RE if include_control_escapes else _JSON_U_ONLY_ESCAPES_RE
    parts: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    last = 0
    if leading_bs_parity % 2 == 1 and text.startswith("\\"):
        # The leading '\' completes an escaped backslash pair started before this window.
        parts.append("\\")
        starts.append(0)
        ends.append(1)
        last = 1
    for match in regex.finditer(text, last):
        m_start, m_end = match.span()
        if m_start > last:
            chunk = text[last:m_start]
            parts.append(chunk)
            starts.extend(range(last, m_start))
            ends.extend(range(last + 1, m_start + 1))
        if include_control_escapes:
            simple = match.group(1)
            hi_hex = match.group(2)
            lo_hex = match.group(3)
            bmp_hex = match.group(4)
        else:
            simple = None
            hi_hex = match.group(1)
            lo_hex = match.group(2)
            bmp_hex = match.group(3)

        if simple is not None:
            parts.append(_JSON_SIMPLE_ESCAPES[simple])
            starts.append(m_start)
            ends.append(m_end)
        elif hi_hex is not None and lo_hex is not None:
            hi = int(hi_hex, 16)
            lo = int(lo_hex, 16)
            parts.append(chr(0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)))
            starts.append(m_start)
            ends.append(m_end)
        elif bmp_hex is not None:
            cp = int(bmp_hex, 16)
            if not (0xD800 <= cp <= 0xDFFF):
                parts.append(chr(cp))
                starts.append(m_start)
                ends.append(m_end)
            else:
                raw_sur = text[m_start:m_end]
                parts.append(raw_sur)
                starts.extend(range(m_start, m_end))
                ends.extend(range(m_start + 1, m_end + 1))
        else:
            # Escaped backslash pair (\\): emit a single literal backslash so a
            # following uXXXX is never mistaken for a Unicode escape.
            parts.append("\\")
            starts.append(m_start)
            ends.append(m_end)
        last = m_end

    if last < len(text):
        tail = text[last:]
        parts.append(tail)
        starts.extend(range(last, len(text)))
        ends.extend(range(last + 1, len(text) + 1))
    return "".join(parts), starts, ends


def _utf8_char_to_byte_offset(raw: bytes, target_char_idx: int) -> int:
    """Return the exact byte offset in raw for target_char_idx in raw.decode('utf-8', 'replace') in O(N)."""
    if target_char_idx <= 0:
        return 0
    try:
        return len(raw.decode("utf-8")[:target_char_idx].encode("utf-8"))
    except UnicodeDecodeError:
        pass
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pos = 0
    chars = 0
    n = len(raw)
    step = 4096
    while pos < n:
        end = min(n, pos + step)
        state = decoder.getstate()
        chunk_text = decoder.decode(raw[pos:end], final=(end == n))
        if chars + len(chunk_text) >= target_char_idx:
            # Exact single-byte walk inside just this <=4 KiB chunk.
            decoder.setstate(state)
            sub_pos = pos
            while sub_pos < end:
                # Re-sync: decode 1 byte at a time using incremental decoder.
                piece = decoder.decode(raw[sub_pos:sub_pos + 1], final=(sub_pos + 1 == n))
                if piece:
                    if chars + len(piece) > target_char_idx:
                        # The target character began at the buffered sequence start.
                        return sub_pos - len(decoder.getstate()[0])
                    chars += len(piece)
                    if chars == target_char_idx:
                        return sub_pos + 1 - len(decoder.getstate()[0])
                sub_pos += 1
            return end
        chars += len(chunk_text)
        pos = end
    return n


def _rule_pattern_fragment(term: str, *, word_boundary: bool) -> str:
    canonical = _canonicalize_for_match(term)
    escaped = re.escape(canonical)
    if not word_boundary:
        return escaped
    prefix = r"(?<![^\W_])" if canonical and canonical[0].isalnum() else ""
    suffix = r"(?![^\W_])" if canonical and canonical[-1].isalnum() else ""
    return f"{prefix}{escaped}{suffix}"


def _strip_diacritics(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


class ReplacementPlan:
    """A non-cascading canonical multi-replacement plan."""

    def __init__(
        self,
        rules: Sequence[Rule],
        *,
        ignore_case: bool = False,
        word_boundary: bool = False,
    ):
        if not rules:
            raise RewriteError("At least one --replace OLD NEW pair is required")
        if any(rule.old == "" for rule in rules):
            raise RewriteError("Search terms may not be empty")

        canonical_rules = [(rule, _canonicalize_for_match(rule.old)) for rule in rules]
        normalize = str.casefold if ignore_case else (lambda value: value)
        normalized = [normalize(canon_old) for _rule, canon_old in canonical_rules]
        if len(set(normalized)) != len(normalized):
            raise RewriteError("Search terms must be unique")

        flags = re.IGNORECASE if ignore_case else 0
        ordered_pairs = sorted(
            canonical_rules,
            key=lambda pair: (len(pair[1]), len(pair[0].old)),
            reverse=True,
        )
        ordered = [rule for rule, _canon_old in ordered_pairs]
        ordered_canon = [canon_old for _rule, canon_old in ordered_pairs]
        self.rules = tuple(rules)
        self.ignore_case = ignore_case
        self.word_boundary = word_boundary
        self._ordered = ordered
        self._ordered_canon = tuple(ordered_canon)
        self._pattern = re.compile(
            "|".join(
                f"({_rule_pattern_fragment(canon_old, word_boundary=word_boundary)})"
                for canon_old in ordered_canon
            ),
            flags,
        )

        # A successful verification is impossible if replacement output itself
        # contains a search term (or canonical equivalent).  Refuse swaps/cascades
        # instead of claiming the old value has disappeared when it has merely
        # been reintroduced.
        for rule in rules:
            match = self._pattern.search(_canonicalize_for_match(rule.new))
            if match is not None:
                matched_old = self._ordered[match.lastindex - 1].old
                raise RewriteError(
                    f"A replacement contains a search term ({rule.new!r} for {rule.old!r} "
                    f"contains {matched_old!r}); the requested rewrite cannot finish with zero matches"
                )
        self._literals = tuple(ordered_canon)
        self._lower_literals = tuple(canon_old.lower() for canon_old in ordered_canon)
        self._folded_literals = tuple(canon_old.casefold() for canon_old in ordered_canon)
        self._has_json_escapable = any(
            any(ch in '\\"/\b\f\n\r\t' for ch in canon_old) for canon_old in ordered_canon
        )
        self._has_non_ascii = any(not canon_old.isascii() for canon_old in ordered_canon)
        _dashes, _dash_table, reverse_map, ic_map = _get_unicode_tables()
        byte_needles: list[bytes] = []
        seen_needles: set[bytes] = set()
        lower_byte_needles: list[bytes] = []
        seen_lower_needles: set[bytes] = set()
        text_byte_needles: list[bytes] = []
        seen_text_needles: set[bytes] = set()
        lower_text_byte_needles: list[bytes] = []
        seen_lower_text_needles: set[bytes] = set()
        lower_escaped_bytes: list[bytes] = []
        seen_escaped: set[bytes] = set()
        u_escapes: set[str] = set()

        def _add_u_escape(ch: str) -> None:
            if len(ch) == 1 and ord(ch) <= 0xFFFF:
                u_escapes.add(f"\\u{ord(ch):04x}")
            else:
                # Supplementary-plane characters serialize as surrogate pairs in JSON.
                escaped_pair = json.dumps(ch, ensure_ascii=True)[1:-1].lower()
                u_escapes.add(escaped_pair)

        for rule, canon_old in ordered_pairs:
            for form in dict.fromkeys((canon_old, rule.old)):
                utf8 = form.encode("utf-8")
                text_candidates = [utf8]
                candidates = [
                    utf8,
                    form.encode("utf-16-le"),
                    form.encode("utf-16-be"),
                ]
                try:
                    latin1 = form.encode("latin-1")
                    candidates.append(latin1)
                    if latin1 != utf8:
                        text_candidates.append(latin1)
                except UnicodeEncodeError:
                    pass
                for needle in text_candidates:
                    if needle not in seen_text_needles:
                        seen_text_needles.add(needle)
                        text_byte_needles.append(needle)
                    low_needle = needle.lower()
                    if low_needle not in seen_lower_text_needles:
                        seen_lower_text_needles.add(low_needle)
                        lower_text_byte_needles.append(low_needle)
                for needle in candidates:
                    if needle not in seen_needles:
                        seen_needles.add(needle)
                        byte_needles.append(needle)
                    low_needle = needle.lower()
                    if low_needle not in seen_lower_needles:
                        seen_lower_needles.add(low_needle)
                        lower_byte_needles.append(low_needle)
                escaped = json.dumps(form, ensure_ascii=True)[1:-1].encode("ascii")
                if escaped != utf8:
                    low_escaped = escaped.lower()
                    if low_escaped not in seen_escaped:
                        seen_escaped.add(low_escaped)
                        lower_escaped_bytes.append(low_escaped)

            for ch in canon_old:
                if ignore_case:
                    variants = set(ic_map.get(ch, (ch,)))
                    variants.update((ch, ch.lower(), ch.upper(), ch.upper().lower()))
                else:
                    variants = {ch}
                for variant in variants:
                    bases = set(variant) | set(unicodedata.normalize("NFD", variant))
                    for base in bases:
                        _add_u_escape(base)
                        for compat_ch in reverse_map.get(base, ()):
                            _add_u_escape(compat_ch)
        self._byte_needles = tuple(byte_needles)
        self._lower_byte_needles = tuple(lower_byte_needles)
        self._text_byte_needles = tuple(text_byte_needles)
        self._lower_text_byte_needles = tuple(lower_text_byte_needles)
        self._lower_json_escaped_bytes = tuple(lower_escaped_bytes)
        self._rule_u_escapes = tuple(sorted(u_escapes))
        self._rule_u_escapes_bytes = tuple(s.encode("ascii") for s in self._rule_u_escapes)
        self._rule_u_prefixes = tuple(sorted({s[:4] for s in self._rule_u_escapes}))
        self._rule_u_prefixes_bytes = tuple(s.encode("ascii") for s in self._rule_u_prefixes)

    def _has_canonical_match(self, canon: str) -> bool:
        if not self.ignore_case:
            if not any(needle in canon for needle in self._literals):
                return False
            return self._pattern.search(canon) is not None if self.word_boundary else True
        if not self._has_non_ascii and canon.isascii():
            low = canon.lower()
            if not any(needle in low for needle in self._lower_literals):
                return False
            return self._pattern.search(canon) is not None if self.word_boundary else True
        return self._pattern.search(canon) is not None

    def replace(self, value: str) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()
        if value.isascii():
            def substitute(match: re.Match[str]) -> str:
                rule = self._ordered[match.lastindex - 1]
                counts[rule.old] += 1
                return rule.new

            return self._pattern.sub(substitute, value), counts

        canon = _canonicalize_for_match(value)
        if not self._has_canonical_match(canon):
            return value, counts

        canon_mapped, segments = _canonicalize_with_spans(value)
        matches: list[tuple[int, int, str]] = []
        for match in self._pattern.finditer(canon_mapped):
            rule = self._ordered[match.lastindex - 1]
            counts[rule.old] += 1
            matches.append((match.start(), match.end(), rule.new))
        if not matches:
            return value, counts
        return _apply_canonical_replacements(value, canon_mapped, segments, matches), counts

    def iter_matches(
        self,
        value: str,
        *,
        rule_old: str | None = None,
    ) -> Iterator[tuple[str, int, int]]:
        """Yield (rule.old, orig_start, orig_end) lazily in O(N + M) across ordered matches."""
        if rule_old is not None:
            flags = re.IGNORECASE if self.ignore_case else 0
            pattern = re.compile(
                _rule_pattern_fragment(rule_old, word_boundary=self.word_boundary),
                flags,
            )
            canon, segments = _canonicalize_with_spans(value)
            seg_idx = 0
            for match in pattern.finditer(canon):
                o_start, o_end, seg_idx = _canonical_span_to_original(
                    segments,
                    match.start(),
                    match.end(),
                    text=value,
                    canon=canon,
                    start_seg_idx=seg_idx,
                )
                yield rule_old, o_start, o_end
            return

        if not self.has_match(value):
            return
        canon, segments = _canonicalize_with_spans(value)
        seg_idx = 0
        for match in self._pattern.finditer(canon):
            matched_old = self._ordered[match.lastindex - 1].old
            o_start, o_end, seg_idx = _canonical_span_to_original(
                segments,
                match.start(),
                match.end(),
                text=value,
                canon=canon,
                start_seg_idx=seg_idx,
            )
            yield matched_old, o_start, o_end

    def find_matches(
        self,
        value: str,
        *,
        rule_old: str | None = None,
        limit: int | None = None,
    ) -> list[tuple[str, int, int]]:
        """Return [(rule.old, orig_start, orig_end), ...] for canonical matches in value."""
        results: list[tuple[str, int, int]] = []
        for item in self.iter_matches(value, rule_old=rule_old):
            results.append(item)
            if limit is not None and len(results) >= limit:
                break
        return results

    def count(self, value: str) -> Counter[str]:
        return self.replace(value)[1]

    def has_match(self, value: str) -> bool:
        if value.isascii():
            return self._has_canonical_match(value)
        return self._has_canonical_match(_canonicalize_for_match(value))

    def _has_json_escape_candidate(self, value: str, *, lowered: str | None = None) -> bool:
        if "\\" not in value:
            return False
        if self._has_json_escapable:
            return True
        if "\\u" not in value:
            return False
        low = value.lower() if lowered is None else lowered
        return (
            any(prefix in low for prefix in self._rule_u_prefixes)
            and any(esc in low for esc in self._rule_u_escapes)
        )

    def may_match_text(self, value: str) -> bool:
        if value.isascii():
            if not self.ignore_case:
                if any(needle in value for needle in self._literals):
                    return True
                return self._has_json_escape_candidate(value)
            if not self._has_non_ascii:
                low = value.lower()
                if any(needle in low for needle in self._lower_literals):
                    return True
                return self._has_json_escape_candidate(value, lowered=low)
        if self.has_match(value):
            return True
        return self._has_json_escape_candidate(value)

    def bytes_may_match(self, data: bytes | mmap.mmap, *, is_text: bool = False) -> bool:
        if not self.ignore_case:
            needles = self._text_byte_needles if is_text else self._byte_needles
            if any(data.find(needle) >= 0 for needle in needles):
                return True
            raw: bytes | None = None
            low: bytes | None = None
            has_backslash = data.find(b"\\") >= 0
            if has_backslash:
                if self._has_json_escapable and is_text:
                    return True
                if self._lower_json_escaped_bytes:
                    raw = bytes(data) if isinstance(data, mmap.mmap) else data
                    low = raw.lower()
                    if any(low.find(needle) >= 0 for needle in self._lower_json_escaped_bytes):
                        return True
                if data.find(b"\\u") >= 0:
                    if low is None:
                        raw = bytes(data) if isinstance(data, mmap.mmap) else data
                        low = raw.lower()
                    if (
                        any(low.find(prefix) >= 0 for prefix in self._rule_u_prefixes_bytes)
                        and any(low.find(esc) >= 0 for esc in self._rule_u_escapes_bytes)
                    ):
                        return True
            if raw is None:
                raw = bytes(data) if isinstance(data, mmap.mmap) else data
            if is_text:
                if raw.isascii():
                    return False
                if self.has_match(raw.decode("utf-8", errors="replace")):
                    return True
                return self.has_match(raw.decode("latin-1"))
            if not raw.isascii():
                if self.has_match(raw.decode("utf-8", errors="replace")):
                    return True
                if self.has_match(raw.decode("latin-1")):
                    return True
            for encoding in ("utf-16-be", "utf-16-le"):
                for offset in (0, 1):
                    aligned = raw[offset:]
                    aligned = aligned[:len(aligned) & ~1]
                    if aligned and self.has_match(aligned.decode(encoding, errors="replace")):
                        return True
            return False

        raw = bytes(data) if isinstance(data, mmap.mmap) else data
        low = raw.lower()
        needles = self._lower_text_byte_needles if is_text else self._lower_byte_needles
        if any(low.find(needle) >= 0 for needle in needles):
            return True
        if low.find(b"\\") >= 0:
            if self._lower_json_escaped_bytes:
                if any(low.find(needle) >= 0 for needle in self._lower_json_escaped_bytes):
                    return True
            if is_text and self._has_json_escapable:
                return True
            if (
                raw.find(b"\\u") >= 0
                and any(low.find(prefix) >= 0 for prefix in self._rule_u_prefixes_bytes)
                and any(low.find(esc) >= 0 for esc in self._rule_u_escapes_bytes)
            ):
                return True
        if is_text:
            if raw.isascii():
                return self._has_non_ascii and self.has_match(raw.decode("ascii"))
            if self.has_match(raw.decode("utf-8", errors="replace")):
                return True
            return self.has_match(raw.decode("latin-1"))
        if not raw.isascii() or self._has_non_ascii:
            if self.has_match(raw.decode("utf-8", errors="replace")):
                return True
            if not raw.isascii() and self.has_match(raw.decode("latin-1")):
                return True
        for encoding in ("utf-16-be", "utf-16-le"):
            for offset in (0, 1):
                aligned = raw[offset:]
                aligned = aligned[:len(aligned) & ~1]
                if aligned and self.has_match(aligned.decode(encoding, errors="replace")):
                    return True
        return False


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

    if not plan.may_match_text(text):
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
    if not literal_match and not plan.may_match_text(text):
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
    rule_counts: dict[str, int] = field(default_factory=dict)
    samples: list[str] = field(default_factory=list)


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

    def add(
        self,
        location: str,
        occurrences: int,
        values: int = 1,
        *,
        rule_counts: dict[str, int] | None = None,
        samples: Sequence[str] | None = None,
    ) -> None:
        if occurrences:
            self.locations.append(
                LocationResult(
                    location,
                    occurrences,
                    values,
                    dict(rule_counts) if rule_counts else {},
                    list(samples) if samples else [],
                )
            )


def _db_label(database: Path, data_dir: Path | None = None) -> str:
    if data_dir is not None:
        try:
            return database.relative_to(data_dir).as_posix()
        except ValueError:
            pass
    return database.name


def _sanitize_excerpt(text: str, start: int, end: int, *, radius: int = 32) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(text) else ""
    before = text[left:start]
    hit = text[start:end]
    after = text[end:right]
    raw = f"{prefix}{before}«{hit}»{after}{suffix}"
    return (
        raw.replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _find_rule_snippet_in_text(
    text: str, plan: ReplacementPlan, rule_old: str | None = None, *, radius: int = 32
) -> tuple[str, str] | None:
    """Return (rule.old, context_snippet) for the first canonical match in text (including JSON strings)."""
    hits = plan.find_matches(text, rule_old=rule_old, limit=1)
    if hits:
        matched_rule, start, end = hits[0]
        return matched_rule, _sanitize_excerpt(text, start, end, radius=radius)

    # Check JSON-decoded strings/keys (handles \uXXXX-escaped matches).
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] in '{["':
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        if parsed is not None:
            stack: list[tuple[str, object]] = [("", parsed)]
            while stack:
                path_label, node = stack.pop()
                if isinstance(node, str):
                    found = _find_rule_snippet_in_text(node, plan, rule_old=rule_old, radius=radius)
                    if found is not None:
                        r_old, excerpt = found
                        return r_old, (f"{path_label}={excerpt}" if path_label else excerpt)
                elif isinstance(node, dict):
                    for k, v in reversed(list(node.items())):
                        if isinstance(k, str):
                            found = _find_rule_snippet_in_text(k, plan, rule_old=rule_old, radius=radius)
                            if found is not None:
                                r_old, excerpt = found
                                return r_old, f"key {excerpt}"
                        child_label = f"{path_label}.{k}" if path_label else str(k)
                        stack.append((child_label, v))
                elif isinstance(node, list):
                    for idx in range(len(node) - 1, -1, -1):
                        stack.append((f"{path_label}[{idx}]", node[idx]))
    return None


def _matched_rule_snippets(
    text: str, plan: ReplacementPlan, *, limit: int = 5
) -> list[tuple[str, str]]:
    """Return [(rule_old, snippet), ...] for distinct rules matching text."""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for rule_old, start, end in plan.find_matches(text):
        if rule_old in seen:
            continue
        seen.add(rule_old)
        results.append((rule_old, _sanitize_excerpt(text, start, end)))
        if len(results) >= limit:
            return results
    if not results:
        counts = rewrite_structured_text(text, plan)[1]
        for rule_old in counts:
            if rule_old in seen:
                continue
            seen.add(rule_old)
            found = _find_rule_snippet_in_text(text, plan, rule_old=rule_old)
            snippet = found[1] if found is not None else _sanitize_excerpt(text, 0, min(len(text), 40), radius=0)
            results.append((rule_old, snippet))
            if len(results) >= limit:
                break
    return results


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


def _database_profile_id(database: Path, data_dir: Path) -> str | None:
    """Return the owning profile directory ID for a discovered DB, or None for root-level DBs."""
    try:
        parts = database.relative_to(data_dir).parts
    except ValueError:
        return None
    if len(parts) <= 1:
        return None
    if parts == ("equation_store", "equations.db"):
        return None
    return parts[0]


def _load_configured_profiles(data_dir: Path, *, strict: bool = False) -> dict[str, str]:
    """Read profile id -> display name mapping from data_dir/config.yaml if present."""
    config_path = data_dir / "config.yaml"
    if not config_path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        if strict:
            raise RewriteError(
                f"Could not read config.yaml to resolve profile names: {type(exc).__name__}"
            ) from exc
        return {}
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        if strict:
            raise RewriteError("Could not read config.yaml to resolve profile names: invalid root format")
        return {}
    raw_profiles = loaded.get("profiles")
    if raw_profiles is None:
        return {}
    if not isinstance(raw_profiles, list):
        if strict:
            raise RewriteError("Could not read config.yaml to resolve profile names: 'profiles' is not a list")
        return {}
    configured: dict[str, str] = {}
    for entry in raw_profiles:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("id")
        if not isinstance(pid, str) or not pid.strip():
            continue
        name = entry.get("name")
        configured[pid] = name if isinstance(name, str) else ""
    return configured


def _format_profile_label(profile_id: str, configured_names: dict[str, str]) -> str:
    name = configured_names.get(profile_id, "").strip()
    if name and name != profile_id:
        return f"{profile_id} ({name})"
    return profile_id


def _lookup_profile_selector(
    selector: str,
    known_ids: set[str],
    configured_names: dict[str, str],
) -> str | None:
    """Resolve a single selector to a profile ID, or None if unmatched; raises on ambiguity."""
    if selector in known_ids:
        return selector
    exact_matches = [
        pid for pid, name in configured_names.items() if name and name == selector
    ]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        joined = ", ".join(sorted(exact_matches))
        raise RewriteError(
            f"Ambiguous profile name {selector!r} matches multiple profiles: {joined}. "
            "Specify the profile ID instead."
        )
    folded = selector.casefold()
    ci_matches = [
        pid for pid, name in configured_names.items() if name and name.casefold() == folded
    ]
    if len(ci_matches) == 1:
        return ci_matches[0]
    if len(ci_matches) > 1:
        joined = ", ".join(sorted(ci_matches))
        raise RewriteError(
            f"Ambiguous profile name {selector!r} matches multiple profiles: {joined}. "
            "Specify the profile ID instead."
        )
    return None


def _resolve_profile_selector(
    selector: str,
    known_ids: set[str],
    configured_names: dict[str, str],
) -> str:
    matched = _lookup_profile_selector(selector, known_ids, configured_names)
    if matched is not None:
        return matched
    available = ", ".join(
        _format_profile_label(pid, configured_names) for pid in sorted(known_ids)
    )
    raise RewriteError(
        f"Unknown profile {selector!r}. Available profiles: {available or '(none)'}"
    )


def _parse_profile_selectors(
    raw_values: Sequence[str] | None,
    known_ids: set[str],
    configured_names: dict[str, str],
) -> list[str]:
    resolved: list[str] = []
    for raw in raw_values or ():
        if not raw or not raw.strip():
            raise RewriteError("Profile selector cannot be empty")
        direct = _lookup_profile_selector(raw, known_ids, configured_names)
        if direct is not None:
            resolved.append(direct)
            continue
        stripped = raw.strip()
        if stripped != raw:
            direct = _lookup_profile_selector(stripped, known_ids, configured_names)
            if direct is not None:
                resolved.append(direct)
                continue
        if "," in raw:
            parts = [part.strip() for part in raw.split(",")]
            if any(not part for part in parts):
                raise RewriteError(f"Empty profile selector in {raw!r}")
            for part in parts:
                resolved.append(_resolve_profile_selector(part, known_ids, configured_names))
        else:
            resolved.append(_resolve_profile_selector(stripped, known_ids, configured_names))
    return list(dict.fromkeys(resolved))


def filter_databases_by_profiles(
    databases: Sequence[Path],
    data_dir: Path,
    *,
    profiles: Sequence[str] | None = None,
    exclude_profiles: Sequence[str] | None = None,
) -> tuple[list[Path], list[str], list[str]]:
    """Filter discovered databases by included/excluded profile IDs or names.

    Returns (selected_databases, selected_profile_labels, skipped_profile_labels).
    """
    include_raw = list(profiles) if profiles else []
    exclude_raw = list(exclude_profiles) if exclude_profiles else []
    filtering = bool(include_raw or exclude_raw)
    discovered_ids = sorted(
        {
            pid
            for db in databases
            if (pid := _database_profile_id(db, data_dir)) is not None
        }
    )
    configured_names = _load_configured_profiles(data_dir, strict=filtering)
    if not filtering:
        return (
            list(databases),
            [_format_profile_label(pid, configured_names) for pid in discovered_ids],
            [],
        )

    known_ids = set(discovered_ids) | set(configured_names.keys())
    include_ids = (
        set(_parse_profile_selectors(include_raw, known_ids, configured_names))
        if include_raw
        else None
    )
    exclude_ids = (
        set(_parse_profile_selectors(exclude_raw, known_ids, configured_names))
        if exclude_raw
        else set()
    )

    selected_dbs: list[Path] = []
    selected_profile_ids: set[str] = set()
    skipped_profile_ids: set[str] = set()
    for db in databases:
        pid = _database_profile_id(db, data_dir)
        if pid is None:
            if include_ids is None:
                selected_dbs.append(db)
            continue
        if include_ids is not None and pid not in include_ids:
            skipped_profile_ids.add(pid)
            continue
        if pid in exclude_ids:
            skipped_profile_ids.add(pid)
            continue
        selected_dbs.append(db)
        selected_profile_ids.add(pid)

    if not selected_dbs:
        if include_ids is not None:
            remaining = include_ids - exclude_ids
            if not remaining:
                raise RewriteError(
                    "No profiles remain after applying --profile and --exclude-profile filters"
                )
            labels = ", ".join(
                _format_profile_label(pid, configured_names) for pid in sorted(remaining)
            )
            raise RewriteError(f"No databases found for selected profile(s): {labels}")
        raise RewriteError("No databases remain after applying --exclude-profile")

    selected_labels = [
        _format_profile_label(pid, configured_names) for pid in sorted(selected_profile_ids)
    ]
    skipped_labels = [
        _format_profile_label(pid, configured_names) for pid in sorted(skipped_profile_ids)
    ]
    return selected_dbs, selected_labels, skipped_labels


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
            if (table_name.lower(), column_name.lower()) in PATH_BASENAME_COLUMNS:
                structural = False
            else:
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


def _rewrite_runtime_args_node(
    value: object, plan: ReplacementPlan, *, depth: int = 0
) -> tuple[object, Counter[str]]:
    if isinstance(value, str):
        if not plan.may_match_text(value):
            return value, Counter()
        if depth <= 4:
            stripped = value.strip()
            if len(stripped) >= 2 and (
                (stripped[0] == "{" and stripped[-1] == "}")
                or (stripped[0] == "[" and stripped[-1] == "]")
            ):
                try:
                    parsed = json.loads(stripped)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    rewritten_node, counts = _rewrite_runtime_args_node(
                        parsed, plan, depth=depth + 1
                    )
                    if counts:
                        start = len(value) - len(value.lstrip())
                        end = len(value.rstrip())
                        serialized = json.dumps(
                            rewritten_node, ensure_ascii=False, separators=(",", ":")
                        )
                        return f"{value[:start]}{serialized}{value[end:]}", counts
                    return value, Counter()
        return plan.replace(value)
    if isinstance(value, list):
        total: Counter[str] = Counter()
        changed = False
        items: list[object] = []
        for item in value:
            new_item, counts = _rewrite_runtime_args_node(item, plan, depth=depth)
            if counts:
                total.update(counts)
                changed = True
            items.append(new_item)
        return (items, total) if changed else (value, total)
    if isinstance(value, dict):
        total = Counter()
        changed = False
        out: dict[object, object] = {}
        has_action = any(
            isinstance(key, str) and key.lower() == "action" for key in value
        )
        for k, item in value.items():
            lowered = k.lower() if isinstance(k, str) else ""
            if lowered in _RUNTIME_ARGS_PROTECTED_KEYS or (
                lowered == "name" and has_action
            ):
                out[k] = item
                continue
            new_item, counts = _rewrite_runtime_args_node(item, plan, depth=depth)
            if counts:
                total.update(counts)
                changed = True
            out[k] = new_item
        return (out, total) if changed else (value, total)
    return value, Counter()


def _column_residual_check_text(
    table_name: str, column_name: str, text: str
) -> str:
    """Normalize JSON for residual checking, excluding opaque base64 image blocks and raw \\u escapes."""
    key = (table_name.lower(), column_name.lower())
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] in '{["':
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            return text
        if key == ("runtime_jobs", "receipt") and isinstance(parsed, dict):
            content = parsed.get("content")
            if isinstance(content, list):
                text_blocks = [
                    block["text"]
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
                return "\n".join(text_blocks)
        if isinstance(parsed, (dict, list, str)):
            return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    return text


def _rewrite_runtime_json(
    key: tuple[str, str], text: str, plan: ReplacementPlan
) -> tuple[str, Counter[str]]:
    """Rewrite prompt-bearing values in runtime JSON columns without renaming control keys."""
    if not plan.may_match_text(text):
        return text, Counter()
    stripped = text.strip()
    if not (len(stripped) >= 2 and stripped[0] == "{" and stripped[-1] == "}"):
        return (text, Counter())
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return (text, Counter())
    if not isinstance(parsed, dict):
        return (text, Counter())

    total: Counter[str] = Counter()
    changed = False
    if key in RUNTIME_ARGS_COLUMNS:
        parsed, total = _rewrite_runtime_args_node(parsed, plan, depth=1)
        changed = bool(total)
    elif key == ("runtime_jobs", "receipt"):
        content = parsed.get("content")
        if isinstance(content, list):
            new_content = []
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    new_text, counts = rewrite_structured_text(block["text"], plan)
                    if counts:
                        total.update(counts)
                        changed = True
                        block = {**block, "text": new_text}
                new_content.append(block)
            if changed:
                parsed = {**parsed, "content": new_content}
    else:
        for field_name in RUNTIME_JSON_TEXT_KEYS[key]:
            value = parsed.get(field_name)
            if isinstance(value, str):
                new_value, counts = rewrite_structured_text(value, plan)
                if counts:
                    total.update(counts)
                    changed = True
                    parsed = {**parsed, field_name: new_value}

    if not changed:
        return text, Counter()
    start = len(text) - len(text.lstrip())
    end = len(text.rstrip())
    serialized = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    return f"{text[:start]}{serialized}{text[end:]}", total


def _split_path_basename(raw: str) -> tuple[str, str, str]:
    """Split a DB path string into (parent, separator, basename) preserving separator style."""
    idx = max(raw.rfind("/"), raw.rfind("\\"))
    if idx < 0:
        return "", "", raw
    return raw[:idx], raw[idx], raw[idx + 1:]


def _rewrite_path_basename(raw: str, plan: ReplacementPlan) -> tuple[str, Counter[str]]:
    """Rewrite only the filename (basename) portion of a DB path string safely."""
    parent, sep, basename = _split_path_basename(raw)
    if not basename or not plan.has_match(basename):
        return raw, Counter()
    new_base, counts = plan.replace(basename)
    if not counts:
        return raw, Counter()
    if (
        not new_base
        or new_base in {".", ".."}
        or "/" in new_base
        or "\\" in new_base
        or "\x00" in new_base
    ):
        return raw, Counter()
    return f"{parent}{sep}{new_base}", counts


def _resolve_db_path(raw: str, *, database: Path, data_dir: Path | None) -> Path:
    path = Path(raw).expanduser()
    if path.parts and path.parts[0] == "@data" and data_dir is not None:
        return data_dir.joinpath(*path.parts[1:])
    if not path.is_absolute():
        return database.parent / path
    return path


def _collect_path_rename_plan(
    databases: Sequence[Path],
    plan: ReplacementPlan,
    *,
    data_dir: Path | None = None,
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Plan filesystem renames for rewritten media_items.file_path / storage_objects.external_path rows."""
    renames_by_src: dict[Path, Path] = {}
    targets: dict[Path, Path] = {}
    blockers: list[str] = []

    for database in databases:
        db_label = _db_label(database, data_dir)
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            for table_name, col_name in sorted(PATH_BASENAME_COLUMNS):
                if table_name not in tables:
                    continue
                cols = {
                    row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table_name)})")
                }
                if col_name not in cols:
                    continue
                qc = _quote(col_name)
                qt = _quote(table_name)
                for rowid, raw in connection.execute(
                    f"SELECT rowid, {qc} FROM {qt} WHERE typeof({qc}) = 'text'"
                ):
                    new_raw, counts = _rewrite_path_basename(raw, plan)
                    if not counts:
                        continue
                    old_path = _resolve_db_path(raw, database=database, data_dir=data_dir)
                    new_path = _resolve_db_path(new_raw, database=database, data_dir=data_dir)
                    if old_path == new_path:
                        continue
                    existing_target = renames_by_src.get(old_path)
                    if existing_target is not None:
                        if existing_target != new_path:
                            blockers.append(
                                f"{db_label}: conflicting rename target for {table_name}.{col_name} "
                                f"(rowid={rowid}): {old_path.name!r} -> {new_path.name!r}"
                            )
                        continue
                    other_src = targets.get(new_path)
                    if other_src is not None and other_src != old_path:
                        blockers.append(
                            f"{db_label}: filename rename collision in {table_name}.{col_name} "
                            f"(rowid={rowid}): both {other_src.name!r} and {old_path.name!r} "
                            f"would rename to {new_path.name!r}"
                        )
                        continue
                    if os.path.lexists(old_path) and os.path.lexists(new_path):
                        same = False
                        try:
                            same = os.path.samefile(old_path, new_path)
                        except OSError:
                            same = False
                        if not same:
                            blockers.append(
                                f"{db_label}: filename rename target already exists on disk for "
                                f"{table_name}.{col_name} (rowid={rowid}): {new_path}"
                            )
                            continue
                    renames_by_src[old_path] = new_path
                    targets[new_path] = old_path

    return list(renames_by_src.items()), blockers


def _apply_path_renames(renames: Sequence[tuple[Path, Path]]) -> None:
    synced_dirs: set[Path] = set()
    for old_path, new_path in renames:
        if not os.path.lexists(old_path):
            continue
        if os.path.lexists(new_path):
            try:
                if os.path.samefile(old_path, new_path):
                    continue
            except OSError:
                pass
            raise RewriteError(f"Filename rename target already exists: {new_path}")
        new_path.parent.mkdir(parents=True, exist_ok=True)
        os.rename(old_path, new_path)
        synced_dirs.add(new_path.parent)
        synced_dirs.add(old_path.parent)
    for directory in synced_dirs:
        if directory.is_dir():
            sync_directory(directory)


def _rewrite_column_text(
    table_name: str, column_name: str, text: str, plan: ReplacementPlan
) -> tuple[str, Counter[str]]:
    key = (table_name.lower(), column_name.lower())
    if key in PATH_BASENAME_COLUMNS:
        return _rewrite_path_basename(text, plan)
    if key in RUNTIME_JSON_COLUMNS:
        return _rewrite_runtime_json(key, text, plan)
    return rewrite_structured_text(text, plan)


def _column_text_has_match(
    table_name: str, column_name: str, text: str, plan: ReplacementPlan
) -> bool:
    key = (table_name.lower(), column_name.lower())
    if key in PATH_BASENAME_COLUMNS:
        return bool(_rewrite_path_basename(text, plan)[1])
    if key in RUNTIME_JSON_COLUMNS:
        return bool(_rewrite_runtime_json(key, text, plan)[1])
    return structured_text_has_match(text, plan)


def _fts_phrase_queries(term: str) -> list[str]:
    """Return deduplicated FTS5 phrase queries for both canonical and raw tokenizations of term."""
    queries: list[str] = []
    for candidate in (_canonicalize_for_match(term), term):
        tokens = re.findall(r"[^\W_]+", candidate, flags=re.UNICODE)
        if not tokens:
            continue
        phrase = '"' + " ".join(tokens).replace('"', '""') + '"'
        if phrase not in queries:
            queries.append(phrase)
    return queries


def _fts_indexed_texts(
    title: object, extracted_prompt: object, generation_metadata: object
) -> list[tuple[str, str]]:
    """Return the (field_name, text) pairs indexed into media_text_search by mts02 triggers."""
    def _to_str(val: object) -> str | None:
        if val is None:
            return None
        if isinstance(val, str):
            return val
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace")
        return str(val)

    fields: list[tuple[str, str]] = []
    t_str = _to_str(title)
    if t_str:
        fields.append(("title", t_str))
    e_str = _to_str(extracted_prompt)
    if e_str:
        fields.append(("extracted_prompt", e_str))
    m_str = _to_str(generation_metadata)
    if m_str:
        try:
            parsed = json.loads(m_str)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            prompt_val = parsed.get("prompt")
            if isinstance(prompt_val, str) and prompt_val:
                fields.append(("generation_metadata.prompt", prompt_val))
            pm = parsed.get("prompt_metadata")
            if isinstance(pm, dict):
                orig = pm.get("original_prompt")
                if isinstance(orig, str) and orig:
                    fields.append(("generation_metadata.original_prompt", orig))
    return fields


def _fts_text_matches_rule(text: str, rule_old: str, *, word_boundary: bool) -> bool:
    """Confirm rule_old (including punctuation like '|' or Unicode dashes) matches canonical folded text."""
    folded_term = _strip_diacritics(_canonicalize_for_match(rule_old))
    folded_text = _strip_diacritics(_canonicalize_for_match(text))
    pattern = _rule_pattern_fragment(folded_term, word_boundary=word_boundary)
    return re.search(pattern, folded_text, re.IGNORECASE) is not None


_FTS5_TOKEN_PROBE_LOCAL = threading.local()


@functools.lru_cache(maxsize=4096)
def _is_fts5_token_char(ch: str) -> bool:
    """Return True if SQLite FTS5 unicode61 treats ch as part of a word token."""
    if ch.isascii():
        return ch.isalnum()
    if 0xD800 <= ord(ch) <= 0xDFFF:
        return False
    conn = getattr(_FTS5_TOKEN_PROBE_LOCAL, "conn", None)
    if conn is None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE VIRTUAL TABLE t USING fts5(b, tokenize='unicode61 remove_diacritics 2')"
        )
        _FTS5_TOKEN_PROBE_LOCAL.conn = conn
    conn.execute("DELETE FROM t")
    conn.execute("INSERT INTO t(b) VALUES (?)", (f"{ch}a",))
    return conn.execute('SELECT 1 FROM t WHERE t MATCH \'"a"\'').fetchone() is None


def _fts_canonical_phrase_matches(
    folded_text: str, pattern: re.Pattern[str], folded_term: str
) -> bool:
    """Check whether pattern matches folded_text on SQLite FTS5 unicode61 whole-token boundaries."""
    need_left = bool(folded_term) and _is_fts5_token_char(folded_term[0])
    need_right = bool(folded_term) and _is_fts5_token_char(folded_term[-1])
    for match in pattern.finditer(folded_text):
        start, end = match.span()
        if need_left and start > 0 and _is_fts5_token_char(folded_text[start - 1]):
            continue
        if need_right and end < len(folded_text) and _is_fts5_token_char(folded_text[end]):
            continue
        return True
    return False


def _media_text_search_hits_by_rule(
    connection: sqlite3.Connection,
    rules: Sequence[Rule],
    *,
    word_boundary: bool = False,
) -> dict[str, int]:
    """Return {rule.old: first_asset_id} for rules with active media_text_search canonical hits."""
    hits: dict[str, int] = {}
    remaining_rules: list[Rule] = []
    for rule in rules:
        phrases = _fts_phrase_queries(rule.old)
        if not phrases:
            continue
        matched_id: int | None = None
        for phrase in phrases:
            for asset_id, title, extracted_prompt, generation_metadata in connection.execute(
                "SELECT a.id, a.title, m.extracted_prompt, m.generation_metadata "
                "FROM assets a "
                "JOIN asset_revisions r ON r.id = a.current_revision_id "
                "JOIN media_items m ON m.id = r.primary_media_id "
                "WHERE a.deleted_at IS NULL "
                "AND m.id IN (SELECT rowid FROM media_text_search WHERE media_text_search MATCH ?)",
                (phrase,),
            ):
                for _fname, ftext in _fts_indexed_texts(title, extracted_prompt, generation_metadata):
                    if _fts_text_matches_rule(ftext, rule.old, word_boundary=word_boundary):
                        matched_id = int(asset_id)
                        break
                if matched_id is not None:
                    break
            if matched_id is not None:
                break
        if matched_id is not None:
            hits[rule.old] = matched_id
        else:
            remaining_rules.append(rule)

    if remaining_rules:
        # FTS5 unicode61 matches whole tokens (including Co/Cn) and does not NFKC-fold
        # fullwidth/compatibility letters or digits (e.g. 'ｗｅｌｌ－ｋｎｏｗｎ' or '１９').
        # Enforce full unicode61 token boundaries in this fallback so neither non-ASCII
        # text elsewhere ('café unwell-known') nor adjacent private-use chars ('\uE000ｗｅｌｌ－ｋｎｏｗｎ')
        # cause false positives.
        pending: dict[str, tuple[re.Pattern[str], str]] = {}
        for rule in remaining_rules:
            folded_term = _strip_diacritics(_canonicalize_for_match(rule.old))
            pending[rule.old] = (
                re.compile(
                    _rule_pattern_fragment(folded_term, word_boundary=True),
                    re.IGNORECASE,
                ),
                folded_term,
            )
        for asset_id, title, extracted_prompt, generation_metadata in connection.execute(
            "SELECT a.id, a.title, m.extracted_prompt, m.generation_metadata "
            "FROM assets a "
            "JOIN asset_revisions r ON r.id = a.current_revision_id "
            "JOIN media_items m ON m.id = r.primary_media_id "
            "WHERE a.deleted_at IS NULL"
        ):
            if not pending:
                break
            for _fname, ftext in _fts_indexed_texts(title, extracted_prompt, generation_metadata):
                if ftext.isascii():
                    continue
                folded_text = _strip_diacritics(_canonicalize_for_match(ftext))
                for rule_old, (pat, folded_term) in list(pending.items()):
                    if _fts_canonical_phrase_matches(folded_text, pat, folded_term):
                        hits[rule_old] = int(asset_id)
                        del pending[rule_old]
                if not pending:
                    break
    return hits


def _collect_media_text_search_blockers(
    connection: sqlite3.Connection,
    database: Path,
    plan: ReplacementPlan,
    *,
    db_label: str | None = None,
) -> list[str]:
    """Return diagnostics for any rule that would still match media_text_search as a phrase after rewrite."""
    label = db_label or database.name
    candidates: dict[int, tuple[int, int, object, int, str | None, object, object]] = {}
    for rule in plan.rules:
        for phrase in _fts_phrase_queries(rule.old):
            for row in connection.execute(
                "SELECT a.id, a.current_revision_id, a.title, m.id, m.file_format, "
                "m.extracted_prompt, m.generation_metadata "
                "FROM assets a JOIN asset_revisions r ON r.id = a.current_revision_id "
                "JOIN media_items m ON m.id = r.primary_media_id "
                "WHERE a.deleted_at IS NULL "
                "AND m.id IN (SELECT rowid FROM media_text_search WHERE media_text_search MATCH ?)",
                (phrase,),
            ):
                candidates[row[0]] = row

    def _decoded_text(raw: object) -> str | None:
        decoded = _database_value_text(raw)
        return decoded[0] if decoded is not None else None

    non_ascii_rule_patterns = [
        (
            re.compile(
                _rule_pattern_fragment(
                    folded_term := _strip_diacritics(_canonicalize_for_match(rule.old)),
                    word_boundary=True,
                ),
                re.IGNORECASE,
            ),
            folded_term,
        )
        for rule in plan.rules
    ]
    for row in connection.execute(
        "SELECT a.id, a.current_revision_id, a.title, m.id, m.file_format, "
        "m.extracted_prompt, m.generation_metadata "
        "FROM assets a JOIN asset_revisions r ON r.id = a.current_revision_id "
        "JOIN media_items m ON m.id = r.primary_media_id WHERE a.deleted_at IS NULL"
    ):
        if row[0] in candidates:
            continue
        matched_candidate = False
        for field in (row[2], row[5], row[6]):
            text = _decoded_text(field)
            if text is not None and plan.may_match_text(text):
                matched_candidate = True
                break
        if not matched_candidate:
            for _fname, ftext in _fts_indexed_texts(row[2], row[5], row[6]):
                if not ftext.isascii():
                    folded = _strip_diacritics(_canonicalize_for_match(ftext))
                    if any(
                        _fts_canonical_phrase_matches(folded, pat, folded_term)
                        for pat, folded_term in non_ascii_rule_patterns
                    ):
                        matched_candidate = True
                        break
        if matched_candidate:
            candidates[row[0]] = row

    if not candidates:
        return []

    blockers: list[str] = []
    rewritten_by_asset: dict[int, tuple[int, object, object, object]] = {}
    with closing(sqlite3.connect(":memory:")) as mem:
        mem.executescript(
            """
            CREATE TABLE assets (
                id INTEGER PRIMARY KEY, current_revision_id INTEGER, title TEXT, deleted_at DATETIME
            );
            CREATE TABLE asset_revisions (id INTEGER PRIMARY KEY, primary_media_id INTEGER);
            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY,
                file_format TEXT,
                extracted_prompt TEXT,
                generation_metadata TEXT
            );
            CREATE VIRTUAL TABLE media_text_search USING fts5(
                prompt, title, content='', contentless_delete=1,
                tokenize='unicode61 remove_diacritics 2'
            );
            """
        )
        for asset_id, rev_id, title, media_id, file_format, extracted_prompt, generation_metadata in candidates.values():
            title_text = _decoded_text(title)
            extracted_text = _decoded_text(extracted_prompt)
            metadata_text = _decoded_text(generation_metadata)
            new_title = (
                _rewrite_column_text("assets", "title", title_text, plan)[0]
                if title_text is not None
                else title
            )
            new_extracted = (
                _rewrite_column_text("media_items", "extracted_prompt", extracted_text, plan)[0]
                if extracted_text is not None
                else extracted_prompt
            )
            new_metadata = (
                _rewrite_column_text("media_items", "generation_metadata", metadata_text, plan)[0]
                if metadata_text is not None
                else generation_metadata
            )
            rewritten_by_asset[asset_id] = (media_id, new_title, new_extracted, new_metadata)
            mem.execute(
                "INSERT INTO assets(id, current_revision_id, title, deleted_at) VALUES (?, ?, ?, NULL)",
                (asset_id, rev_id, new_title),
            )
            mem.execute(
                "INSERT INTO asset_revisions(id, primary_media_id) VALUES (?, ?)",
                (rev_id, media_id),
            )
            mem.execute(
                "INSERT INTO media_items(id, file_format, extracted_prompt, generation_metadata) "
                "VALUES (?, ?, ?, ?)",
                (media_id, file_format, new_extracted, new_metadata),
            )
            # Match mts02's SQLite trigger expression verbatim (including duplicate-key behavior).
            mem.execute(
                "INSERT INTO media_text_search(rowid, prompt, title) VALUES (?, "
                "coalesce(?, '') || ' ' || "
                "coalesce(CASE WHEN json_valid(?) AND json_type(?, '$.prompt') = 'text' "
                "THEN json_extract(?, '$.prompt') END, '') || ' ' || "
                "coalesce(CASE WHEN json_valid(?) AND json_type(?, '$.prompt_metadata.original_prompt') = 'text' "
                "THEN json_extract(?, '$.prompt_metadata.original_prompt') END, ''), ?)",
                (
                    media_id,
                    new_extracted,
                    new_metadata,
                    new_metadata,
                    new_metadata,
                    new_metadata,
                    new_metadata,
                    new_metadata,
                    new_title or "",
                ),
            )
        hits_by_rule = _media_text_search_hits_by_rule(
            mem, plan.rules, word_boundary=plan.word_boundary
        )
        for rule in plan.rules:
            hit_asset_id = hits_by_rule.get(rule.old)
            if hit_asset_id is not None:
                hint = " (try --ignore-case)" if not plan.ignore_case else ""
                detail = f"asset_id={hit_asset_id}"
                rec = rewritten_by_asset.get(hit_asset_id)
                if rec is not None:
                    media_id, new_title, new_extracted, new_metadata = rec
                    detail = f"asset_id={hit_asset_id}, media_id={media_id}"
                    ci_plan = ReplacementPlan(
                        [rule], ignore_case=True, word_boundary=plan.word_boundary
                    )
                    matched_field = False
                    for fname, ftext in _fts_indexed_texts(new_title, new_extracted, new_metadata):
                        found = _find_rule_snippet_in_text(ftext, ci_plan, rule_old=rule.old)
                        if found is not None:
                            detail += f", {fname}={found[1]}"
                            matched_field = True
                            break
                        if _fts_text_matches_rule(ftext, rule.old, word_boundary=plan.word_boundary):
                            detail += f", {fname}={_sanitize_excerpt(ftext, 0, min(len(ftext), 64), radius=0)}"
                            matched_field = True
                            break
                    if not matched_field:
                        for fname, ftext in _fts_indexed_texts(new_title, new_extracted, new_metadata):
                            detail += f", {fname}={_sanitize_excerpt(ftext, 0, min(len(ftext), 64), radius=0)}"
                            break
                blockers.append(
                    f"{label}: media_text_search would still return a target search hit after rewrite "
                    f"for {rule.old!r} ({detail}){hint}"
                )
    return blockers


def _assert_media_text_search_will_clear(
    connection: sqlite3.Connection,
    database: Path,
    plan: ReplacementPlan,
    *,
    db_label: str | None = None,
) -> None:
    blockers = _collect_media_text_search_blockers(
        connection, database, plan, db_label=db_label
    )
    if blockers:
        raise RewriteError("\n".join(blockers))


@dataclass(frozen=True)
class _DbPreflightChunkTask:
    db_path: str
    db_label: str
    table_name: str
    col_names: tuple[str, ...]
    is_struct_flags: tuple[bool, ...]
    has_rowid: bool
    rowid_range: tuple[int, int] | None


def _scan_preflight_chunk_worker(
    task: _DbPreflightChunkTask,
) -> list[tuple[str, str, str, str, int, object, str]]:
    plan = _WORKER_PLAN
    assert plan is not None
    conn = _WORKER_DB_CONNS.get(task.db_path)
    if conn is None:
        uri = f"{Path(task.db_path).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        _WORKER_DB_CONNS[task.db_path] = conn
    return _scan_preflight_table_chunk(
        conn,
        task.db_label,
        task.table_name,
        task.col_names,
        task.is_struct_flags,
        task.has_rowid,
        task.rowid_range,
        plan,
    )


def _scan_preflight_table_chunk(
    connection: sqlite3.Connection,
    db_label: str,
    table_name: str,
    col_names: tuple[str, ...],
    is_struct_flags: tuple[bool, ...],
    has_rowid: bool,
    rowid_range: tuple[int, int] | None,
    plan: ReplacementPlan,
    *,
    max_per_chunk: int = 25,
) -> list[tuple[str, str, str, str, int, object, str]]:
    def _has_residual(text: str) -> bool:
        return plan.has_match(text) or structured_text_has_match(text, plan)

    grouped: dict[tuple[str, str, str, str], list[object]] = {}
    sql, params = _build_table_select_sql(
        table_name, col_names, "", rowid_range, include_rowid=has_rowid
    )
    may_match = plan.may_match_text
    offset = 1 if has_rowid else 0
    for row in connection.execute(sql, params):
        rowid = row[0] if has_rowid else None
        for idx, value in enumerate(row[offset:]):
            if value is None:
                continue
            if isinstance(value, str):
                text = value
            else:
                decoded = _database_value_text(value)
                if decoded is None:
                    continue
                text = decoded[0]
            if not may_match(text):
                continue
            col_name = col_names[idx]
            if is_struct_flags[idx]:
                if not _has_residual(text):
                    continue
                kind = "preserved structural value"
                check_text = text
            else:
                rewritten, _counts = _rewrite_column_text(
                    table_name, col_name, text, plan
                )
                check_text = _column_residual_check_text(table_name, col_name, rewritten)
                if not _has_residual(check_text):
                    continue
                kind = "preserved value"
            matches = _matched_rule_snippets(check_text, plan)
            if not matches:
                matches = [("<matched>", _sanitize_excerpt(check_text, 0, min(len(check_text), 48), radius=0))]
            loc = f"{table_name}.{col_name}"
            for rule_old, snippet in matches:
                key = (db_label, kind, loc, rule_old)
                entry = grouped.get(key)
                if entry is None:
                    if len(grouped) < max_per_chunk:
                        grouped[key] = [1, rowid, snippet]
                else:
                    entry[0] = int(entry[0]) + 1
    return [
        (db_l, kind, loc, rule_old, int(entry[0]), entry[1], str(entry[2]))
        for (db_l, kind, loc, rule_old), entry in grouped.items()
    ]


def _collect_preserved_db_blockers(
    databases: Sequence[Path],
    plan: ReplacementPlan,
    *,
    data_dir: Path | None = None,
    workers: int = 1,
    max_blockers: int = 25,
) -> list[str]:
    """Collect diagnostics for preserved structural/runtime/schema/FTS5 DB blockers."""
    def _has_residual(text: str) -> bool:
        return plan.has_match(text) or structured_text_has_match(text, plan)

    # Deduplicate by (db_label, kind, location, rule_old) -> [count, first_rowid, snippet]
    grouped: dict[tuple[str, str, str, str], list[object]] = {}
    extra_blockers: list[str] = []
    chunk_tasks: list[_DbPreflightChunkTask] = []
    proc_workers = min(workers, os.cpu_count() or 4)

    def _merge_grouped(
        db_label: str,
        kind: str,
        location: str,
        rule_old: str,
        count: int,
        rowid: object,
        snippet: str,
    ) -> None:
        key = (db_label, kind, location, rule_old)
        entry = grouped.get(key)
        if entry is None:
            if len(grouped) < max_blockers:
                grouped[key] = [count, rowid, snippet]
        else:
            entry[0] = int(entry[0]) + count

    def _record_text_blocker(
        db_label: str, kind: str, location: str, rowid: object, text: str
    ) -> None:
        matches = _matched_rule_snippets(text, plan)
        if not matches:
            matches = [("<matched>", _sanitize_excerpt(text, 0, min(len(text), 48), radius=0))]
        for rule_old, snippet in matches:
            _merge_grouped(db_label, kind, location, rule_old, 1, rowid, snippet)

    for database in databases:
        db_label = _db_label(database, data_dir)
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            for obj_type, obj_name, sql in connection.execute(
                "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
            ):
                if plan.has_match(sql):
                    _record_text_blocker(
                        db_label,
                        "SQLite schema definition",
                        f"{obj_type} {obj_name}",
                        None,
                        sql,
                    )
            by_table: dict[str, list[tuple[str, bool]]] = {}
            for table_name, column_name, is_structural in _iter_classified_columns(connection):
                by_table.setdefault(table_name, []).append((column_name, is_structural))

            for table_name, col_specs in by_table.items():
                quoted_table = _quote(table_name)
                has_filtered = any(
                    not is_structural and _column_row_filter(connection, table_name, col_name)
                    for col_name, is_structural in col_specs
                )
                has_rowid = True
                try:
                    bounds = connection.execute(
                        f"SELECT MIN(rowid), MAX(rowid) FROM {quoted_table}"
                    ).fetchone()
                except sqlite3.OperationalError:
                    has_rowid = False
                    bounds = None

                if not has_filtered:
                    col_names = tuple(col_name for col_name, _ in col_specs)
                    is_struct_flags = tuple(is_structural for _, is_structural in col_specs)
                    if not has_rowid:
                        chunk_tasks.append(
                            _DbPreflightChunkTask(
                                str(database), db_label, table_name, col_names, is_struct_flags, False, None
                            )
                        )
                    elif bounds is not None and bounds[0] is not None:
                        min_id, max_id = int(bounds[0]), int(bounds[1])
                        span = max_id - min_id + 1
                        if span <= _DB_SCAN_ROWID_CHUNK or proc_workers <= 1:
                            chunk_tasks.append(
                                _DbPreflightChunkTask(
                                    str(database), db_label, table_name, col_names, is_struct_flags, True, (min_id, max_id)
                                )
                            )
                        else:
                            target_chunks = min(256, max(proc_workers * 4, span // _DB_SCAN_ROWID_CHUNK))
                            step = max(1, (span + target_chunks - 1) // target_chunks)
                            for start in range(min_id, max_id + 1, step):
                                end = min(max_id, start + step - 1)
                                chunk_tasks.append(
                                    _DbPreflightChunkTask(
                                        str(database), db_label, table_name, col_names, is_struct_flags, True, (start, end)
                                    )
                                )
                    continue

                rowid_prefix = "rowid, " if has_rowid else ""
                for column_name, is_structural in col_specs:
                    quoted_column = _quote(column_name)
                    key = (table_name.lower(), column_name.lower())
                    if is_structural:
                        for row in connection.execute(
                            f"SELECT {rowid_prefix}{quoted_column} FROM {quoted_table} "
                            f"WHERE typeof({quoted_column}) IN ('text', 'blob')"
                        ):
                            rowid = row[0] if has_rowid else None
                            value = row[1] if has_rowid else row[0]
                            decoded = _database_value_text(value)
                            if decoded is not None and _has_residual(decoded[0]):
                                _record_text_blocker(
                                    db_label,
                                    "preserved structural value",
                                    f"{table_name}.{column_name}",
                                    rowid,
                                    decoded[0],
                                )
                        continue

                    row_filter = _column_row_filter(connection, table_name, column_name)
                    if row_filter:
                        predicate = COLUMN_ROW_FILTERS[key]
                        for row in connection.execute(
                            f"SELECT {rowid_prefix}{quoted_column} FROM {quoted_table} "
                            f"WHERE typeof({quoted_column}) IN ('text', 'blob') "
                            f"AND ({predicate}) IS NOT 1"
                        ):
                            rowid = row[0] if has_rowid else None
                            value = row[1] if has_rowid else row[0]
                            decoded = _database_value_text(value)
                            if decoded is not None and _has_residual(decoded[0]):
                                _record_text_blocker(
                                    db_label,
                                    "pending runtime state",
                                    f"{table_name}.{column_name}",
                                    rowid,
                                    decoded[0],
                                )

                    for row in connection.execute(
                        f"SELECT {rowid_prefix}{quoted_column} FROM {quoted_table} "
                        f"WHERE typeof({quoted_column}) IN ('text', 'blob'){row_filter}"
                    ):
                        rowid = row[0] if has_rowid else None
                        value = row[1] if has_rowid else row[0]
                        decoded = _database_value_text(value)
                        if decoded is None:
                            continue
                        text = decoded[0]
                        if not plan.may_match_text(text):
                            continue
                        rewritten, _counts = _rewrite_column_text(
                            table_name, column_name, text, plan
                        )
                        check_text = _column_residual_check_text(
                            table_name, column_name, rewritten
                        )
                        if _has_residual(check_text):
                            _record_text_blocker(
                                db_label,
                                "preserved value",
                                f"{table_name}.{column_name}",
                                rowid,
                                check_text,
                            )
            if "media_text_search" in fts_tables(connection):
                extra_blockers.extend(
                    _collect_media_text_search_blockers(
                        connection, database, plan, db_label=db_label
                    )
                )

    if chunk_tasks:
        if proc_workers > 1 and len(chunk_tasks) >= 4:
            start_method = (
                "forkserver"
                if "forkserver" in multiprocessing.get_all_start_methods()
                else "spawn"
            )
            mp_context = multiprocessing.get_context(start_method)
            with concurrent.futures.ProcessPoolExecutor(
                max_workers=proc_workers,
                mp_context=mp_context,
                initializer=_init_scan_worker,
                initargs=(plan.rules, plan.ignore_case, plan.word_boundary),
            ) as executor:
                for chunk_hits in executor.map(_scan_preflight_chunk_worker, chunk_tasks):
                    for item in chunk_hits:
                        _merge_grouped(*item)
        else:
            conns: dict[str, sqlite3.Connection] = {}
            try:
                for task in chunk_tasks:
                    conn = conns.get(task.db_path)
                    if conn is None:
                        uri = f"{Path(task.db_path).as_uri()}?mode=ro"
                        conn = sqlite3.connect(uri, uri=True)
                        conn.execute("PRAGMA query_only = ON")
                        conns[task.db_path] = conn
                    for item in _scan_preflight_table_chunk(
                        conn,
                        task.db_label,
                        task.table_name,
                        task.col_names,
                        task.is_struct_flags,
                        task.has_rowid,
                        task.rowid_range,
                        plan,
                    ):
                        _merge_grouped(*item)
            finally:
                for conn in conns.values():
                    conn.close()

    lines: list[str] = []
    for (db_label, kind, location, rule_old), entry in grouped.items():
        count, first_rowid, snippet = entry
        if kind == "SQLite schema definition":
            lines.append(
                f"{db_label}: search term {rule_old!r} matches SQLite schema definition "
                f"({location}): {snippet}"
            )
        else:
            row_info = (
                f"{count} rows; first rowid={first_rowid}"
                if first_rowid is not None and int(count) > 1
                else (
                    f"rowid={first_rowid}"
                    if first_rowid is not None
                    else (f"{count} rows" if int(count) > 1 else "1 row")
                )
            )
            lines.append(
                f"{db_label}: search term {rule_old!r} matches {kind} in {location} "
                f"({row_info}): {snippet}"
            )
    _renames, rename_blockers = _collect_path_rename_plan(
        databases, plan, data_dir=data_dir
    )
    lines.extend(extra_blockers)
    lines.extend(rename_blockers)
    return lines


def _assert_no_preserved_db_matches(
    databases: Sequence[Path],
    plan: ReplacementPlan,
    *,
    data_dir: Path | None = None,
    workers: int = 1,
) -> None:
    """Reject plans that match preserved structural/runtime DB values before mutating anything."""
    blockers = _collect_preserved_db_blockers(
        databases, plan, data_dir=data_dir, workers=workers
    )
    if blockers:
        if len(blockers) == 1:
            raise RewriteError(blockers[0])
        joined = "\n  • ".join(blockers)
        raise RewriteError(f"{len(blockers)} preflight blockers prevent rewrite:\n  • {joined}")


def _column_row_filter(
    connection: sqlite3.Connection, table_name: str, column_name: str
) -> str:
    predicate = COLUMN_ROW_FILTERS.get((table_name.lower(), column_name.lower()))
    if not predicate:
        return ""
    columns = {
        row[1].lower()
        for row in connection.execute(f"PRAGMA table_info({_quote(table_name)})")
    }
    if "state" not in columns:
        return ""
    return f" AND ({predicate})"


def _grouped_table_text_columns(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, tuple[str, ...]]]:
    grouped: dict[tuple[str, str], list[str]] = {}
    for table_name, column_name in _database_text_columns(connection):
        row_filter = _column_row_filter(connection, table_name, column_name)
        grouped.setdefault((table_name, row_filter), []).append(column_name)
    return [
        (table_name, row_filter, tuple(columns))
        for (table_name, row_filter), columns in grouped.items()
    ]


def _build_table_select_sql(
    table_name: str,
    columns: Sequence[str],
    row_filter: str,
    rowid_range: tuple[int, int] | None,
    *,
    include_rowid: bool = False,
) -> tuple[str, tuple[object, ...]]:
    select_exprs = ", ".join(
        f"CASE WHEN typeof({qc}) = 'text' THEN {qc} "
        f"WHEN typeof({qc}) = 'blob' AND instr({qc}, x'00') = 0 THEN {qc} END"
        for qc in (_quote(col) for col in columns)
    )
    if include_rowid:
        select_exprs = f"rowid, {select_exprs}"
    where_parts: list[str] = []
    params: list[object] = []
    if rowid_range is not None:
        where_parts.append("rowid >= ? AND rowid <= ?")
        params.extend(rowid_range)
    if row_filter:
        where_parts.append(row_filter.removeprefix(" AND "))
    where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    sql = f"SELECT {select_exprs} FROM {_quote(table_name)}{where_clause}"
    return sql, tuple(params)


def _scan_table_chunk(
    connection: sqlite3.Connection,
    db_name: str,
    table_name: str,
    columns: Sequence[str],
    row_filter: str,
    rowid_range: tuple[int, int] | None,
    plan: ReplacementPlan,
) -> list[tuple[str, int, int, dict[str, int], list[str]]]:
    sql, params = _build_table_select_sql(table_name, columns, row_filter, rowid_range)
    occ_counts = [0] * len(columns)
    val_counts = [0] * len(columns)
    per_rule: list[Counter[str]] = [Counter() for _ in columns]
    samples: list[list[str]] = [[] for _ in columns]
    col_names = tuple(columns)
    may_match = plan.may_match_text
    for row in connection.execute(sql, params):
        for idx, value in enumerate(row):
            if value is None:
                continue
            if isinstance(value, str):
                if not may_match(value):
                    continue
                text = value
            else:
                decoded = _database_value_text(value)
                if decoded is None or not may_match(decoded[0]):
                    continue
                text = decoded[0]
            counts = _rewrite_column_text(table_name, col_names[idx], text, plan)[1]
            if counts:
                occ_counts[idx] += sum(counts.values())
                val_counts[idx] += 1
                per_rule[idx].update(counts)
                if len(samples[idx]) < 3:
                    for rule_old in counts:
                        found = _find_rule_snippet_in_text(text, plan, rule_old=rule_old)
                        if found is not None:
                            entry = f"{rule_old}: {found[1]}"
                            if entry not in samples[idx]:
                                samples[idx].append(entry)
                                if len(samples[idx]) >= 3:
                                    break
    prefix = f"{db_name}:" if db_name else ""
    return [
        (
            f"{prefix}{table_name}.{col_names[idx]}",
            occ_counts[idx],
            val_counts[idx],
            dict(per_rule[idx]),
            samples[idx],
        )
        for idx in range(len(col_names))
        if occ_counts[idx]
    ]


def scan_database(path: Path, plan: ReplacementPlan, *, data_dir: Path | None = None) -> ScanReport:
    report = ScanReport()
    db_label = _db_label(path, data_dir)
    uri = f"{path.as_uri()}?mode=ro"
    # closing() as well as the connection context manager: sqlite3's own
    # __exit__ only commits, it never closes, and a leaked reader keeps the
    # WAL sidecars alive for the rest of the process.
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only = ON")
        for table_name, row_filter, columns in _grouped_table_text_columns(connection):
            for loc, occ, vals, rule_counts, samples in _scan_table_chunk(
                connection, db_label, table_name, columns, row_filter, None, plan
            ):
                report.add(loc, occ, vals, rule_counts=rule_counts, samples=samples)
    return report


_DEFAULT_SCAN_DATABASE = scan_database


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

        def replace_value(table_name: str, column_name: str, value: object) -> object:
            decoded = _database_value_text(value)
            if decoded is None:
                return value
            rewritten = _rewrite_column_text(table_name, column_name, decoded[0], plan)[0]
            return rewritten.encode("utf-8") if decoded[1] else rewritten

        def has_match(table_name: str, column_name: str, value: object) -> int:
            decoded = _database_value_text(value)
            return int(
                decoded is not None
                and _column_text_has_match(table_name, column_name, decoded[0], plan)
            )

        connection.create_function("stimma_rewrite", 3, replace_value)
        connection.create_function("stimma_has_rewrite", 3, has_match)
        _merge_report(
            report,
            _rewrite_normalized_vocabularies(
                connection,
                plan,
                location_prefix=path.name,
            ),
        )
        for table_name, row_filter, columns in _grouped_table_text_columns(connection):
            matched_columns = _scan_table_chunk(
                connection, "", table_name, columns, row_filter, None, plan
            )
            if not matched_columns:
                continue
            quoted_table = _quote(table_name)
            for loc, occurrences, value_count, rule_counts, samples in matched_columns:
                column_name = loc.split(".", 1)[1]
                quoted_column = _quote(column_name)
                connection.execute(
                    f"UPDATE {quoted_table} SET {quoted_column} = stimma_rewrite(?, ?, {quoted_column}) "
                    f"WHERE typeof({quoted_column}) IN ('text', 'blob'){row_filter} "
                    f"AND stimma_has_rewrite(?, ?, {quoted_column})",
                    (table_name, column_name, table_name, column_name),
                )
                report.add(
                    f"{path.name}:{table_name}.{column_name}",
                    occurrences,
                    value_count,
                    rule_counts=rule_counts,
                    samples=samples,
                )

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
    for table_name, row_filter, columns in _grouped_table_text_columns(connection):
        for loc, occ, vals, rule_counts, samples in _scan_table_chunk(
            connection, "", table_name, columns, row_filter, None, plan
        ):
            report.add(loc, occ, vals, rule_counts=rule_counts, samples=samples)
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
        decoded = payload.decode("utf-8", errors="replace")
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


def _rewrite_png_chunk(
    chunk_type: bytes, payload: bytes, plan: ReplacementPlan
) -> tuple[bytes, bytes, int]:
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
        if not count:
            return chunk_type, payload, 0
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
        count = count1 + count2 + count3
        if not count:
            return chunk_type, payload, 0
        if flag == b"\x01":
            new_text = zlib.compress(new_text)
        rewritten = (
            new_keyword + b"\x00" + flag + method + language + b"\x00"
            + new_translated + b"\x00" + new_text
        )
    elif chunk_type == b"eXIf":
        rewritten, count = _rewrite_exif_payload(payload, plan, png=True)
    return out_type, rewritten, count


def _scan_png_chunk(chunk_type: bytes, payload: bytes, plan: ReplacementPlan) -> int:
    """Count matches in a PNG metadata chunk without recompressing or unnecessary parsing."""
    if chunk_type == b"tEXt":
        if b"\x00" not in payload:
            raise RewriteError("Malformed PNG tEXt chunk")
        if not plan.bytes_may_match(payload, is_text=True):
            return 0
        return _rewrite_png_chunk(chunk_type, payload, plan)[2]
    if chunk_type == b"zTXt":
        if b"\x00" not in payload:
            raise RewriteError("Malformed PNG zTXt chunk")
        keyword, compressed = payload.split(b"\x00", 1)
        if not compressed or compressed[0] != 0:
            raise RewriteError("Unsupported PNG zTXt compression")
        text = zlib.decompress(compressed[1:])
        if not plan.bytes_may_match(keyword, is_text=True) and not plan.bytes_may_match(text, is_text=True):
            return 0
        return _replace_encoded_text(keyword, plan, "latin-1")[1] + _replace_png_text_field(text, plan)[1]
    if chunk_type == b"iTXt":
        if b"\x00" not in payload:
            raise RewriteError("Malformed PNG iTXt chunk")
        keyword, remainder = payload.split(b"\x00", 1)
        if len(remainder) < 2:
            raise RewriteError("Malformed PNG iTXt chunk")
        flag, _method, remainder = remainder[:1], remainder[1:2], remainder[2:]
        parts = remainder.split(b"\x00", 2)
        if len(parts) != 3:
            raise RewriteError("Malformed PNG iTXt chunk")
        _language, translated, text = parts
        if flag == b"\x01":
            text = zlib.decompress(text)
        elif flag != b"\x00":
            raise RewriteError("Unsupported PNG iTXt compression flag")
        if (
            not plan.bytes_may_match(keyword, is_text=True)
            and not plan.bytes_may_match(translated, is_text=True)
            and not plan.bytes_may_match(text, is_text=True)
        ):
            return 0
        return (
            _replace_encoded_text(keyword, plan, "latin-1")[1]
            + _replace_encoded_text(translated, plan, "utf-8")[1]
            + _replace_encoded_text(text, plan, "utf-8")[1]
        )
    if chunk_type == b"eXIf":
        if not plan.bytes_may_match(payload, is_text=False):
            return 0
        return _rewrite_exif_payload(payload, plan, png=True)[1]
    return 0


def rewrite_png_bytes(data: bytes, plan: ReplacementPlan) -> tuple[bytes, int]:
    output = bytearray(PNG_HEADER)
    total = 0
    for chunk_type, payload in _png_chunks(data):
        if chunk_type == PNG_TRAILING_DATA:
            output.extend(payload)
            continue
        out_type, rewritten, count = _rewrite_png_chunk(chunk_type, payload, plan)
        total += count
        output.extend(_pack_png_chunk(out_type, rewritten))
    return bytes(output), total


def _open_scan_fd(path: Path) -> tuple[int, int, tuple[int, int] | None]:
    """Open a file read-only without updating atime when supported."""
    base_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    noatime = getattr(os, "O_NOATIME", 0)
    if noatime:
        try:
            fd = os.open(path, base_flags | noatime)
            return fd, os.fstat(fd).st_size, None
        except PermissionError:
            pass
    fd = os.open(path, base_flags)
    st = os.fstat(fd)
    return fd, st.st_size, (st.st_atime_ns, st.st_mtime_ns)


def _pread_exact(fd: int, length: int, offset: int) -> bytes:
    if length <= 0:
        return b""
    if hasattr(os, "pread"):
        chunk = os.pread(fd, length, offset)
        if len(chunk) == length or not chunk:
            return chunk
        parts = [chunk]
        read_len = len(chunk)
        while read_len < length:
            more = os.pread(fd, length - read_len, offset + read_len)
            if not more:
                break
            parts.append(more)
            read_len += len(more)
        return b"".join(parts)
    os.lseek(fd, offset, os.SEEK_SET)
    chunk = os.read(fd, length)
    if len(chunk) == length or not chunk:
        return chunk
    parts = [chunk]
    read_len = len(chunk)
    while read_len < length:
        more = os.read(fd, length - read_len)
        if not more:
            break
        parts.append(more)
        read_len += len(more)
    return b"".join(parts)


def _read_at(fd: int, head_buf: bytes, offset: int, length: int) -> bytes:
    end = offset + length
    if end <= len(head_buf):
        return head_buf[offset:end]
    return _pread_exact(fd, length, offset)


def _scan_png_fd(fd: int, file_size: int, head_buf: bytes, plan: ReplacementPlan) -> int:
    """Count PNG metadata matches, stopping at the first IDAT pixel chunk."""
    offset = len(PNG_HEADER)
    total = 0
    while offset < file_size:
        if offset + 12 > file_size:
            raise RewriteError("Truncated PNG chunk")
        chunk_header = _read_at(fd, head_buf, offset, 8)
        if len(chunk_header) != 8:
            raise RewriteError("Truncated PNG chunk")
        length, chunk_type = struct.unpack(">I4s", chunk_header)
        end = offset + 12 + length
        if end > file_size:
            raise RewriteError("Truncated PNG payload")
        if chunk_type == b"IDAT" or chunk_type == b"IEND":
            return total
        if chunk_type in _PNG_METADATA_CHUNKS:
            body = _read_at(fd, head_buf, offset + 8, length + 4)
            if len(body) != length + 4:
                raise RewriteError("Truncated PNG payload")
            payload = body[:length]
            expected_crc = struct.unpack(">I", body[length:])[0]
            actual_crc = zlib.crc32(payload, zlib.crc32(chunk_type)) & 0xFFFFFFFF
            if expected_crc != actual_crc:
                raise RewriteError(f"PNG chunk {chunk_type!r} has an invalid CRC")
            total += _scan_png_chunk(chunk_type, payload, plan)
        offset = end
    raise RewriteError("PNG has no IEND chunk")


def _rewrite_jpeg_segment(
    marker: int, payload: bytes, plan: ReplacementPlan
) -> tuple[bytes, int]:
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
    return rewritten, count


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
        rewritten, count = _rewrite_jpeg_segment(marker, payload, plan)
        if len(rewritten) + 2 > 0xFFFF:
            raise RewriteError("Rewritten JPEG metadata segment exceeds 64 KiB")
        output.extend(marker_prefix)
        output.extend(struct.pack(">H", len(rewritten) + 2))
        output.extend(rewritten)
        total += count
        offset += length
    return bytes(output), total


def _scan_jpeg_fd(fd: int, file_size: int, head_buf: bytes, plan: ReplacementPlan) -> int:
    """Count JPEG metadata matches, stopping immediately at Start of Scan (0xDA)."""
    offset = len(JPEG_HEADER)
    total = 0
    while offset < file_size:
        prefix = _read_at(fd, head_buf, offset, 1)
        if not prefix or prefix[0] != 0xFF:
            raise RewriteError("Malformed JPEG marker stream")
        offset += 1
        while True:
            nxt = _read_at(fd, head_buf, offset, 1)
            if not nxt:
                raise RewriteError("Truncated JPEG marker")
            offset += 1
            if nxt[0] != 0xFF:
                marker = nxt[0]
                break
        if marker == 0xDA:  # Start of scan: compressed pixels continue to EOF.
            return total
        if marker in {0x01, *range(0xD0, 0xDA)}:
            continue
        if offset + 2 > file_size:
            raise RewriteError("Truncated JPEG segment length")
        raw_len = _read_at(fd, head_buf, offset, 2)
        if len(raw_len) != 2:
            raise RewriteError("Truncated JPEG segment length")
        length = struct.unpack(">H", raw_len)[0]
        if length < 2 or offset + length > file_size:
            raise RewriteError("Invalid JPEG segment length")
        payload_len = length - 2
        if marker in (0xE1, 0xFE):
            payload = _read_at(fd, head_buf, offset + 2, payload_len)
            if len(payload) != payload_len:
                raise RewriteError("Invalid JPEG segment length")
            if plan.bytes_may_match(payload, is_text=(marker == 0xFE or payload.startswith(b"http://ns.adobe.com/"))):
                _rewritten, count = _rewrite_jpeg_segment(marker, payload, plan)
                total += count
        offset += length
    return total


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
    preflight_blockers: list[str] = field(default_factory=list)
    selected_profiles: list[str] = field(default_factory=list)
    skipped_profiles: list[str] = field(default_factory=list)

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


_WORKER_PLAN: ReplacementPlan | None = None
_WORKER_DB_CONNS: dict[str, sqlite3.Connection] = {}
_FILE_SCAN_BATCH_SIZE = 64
_DB_SCAN_ROWID_CHUNK = 2000


def _close_worker_db_conns() -> None:
    for conn in _WORKER_DB_CONNS.values():
        try:
            conn.close()
        except Exception:
            pass
    _WORKER_DB_CONNS.clear()


def _init_scan_worker(
    rules: tuple[Rule, ...], ignore_case: bool, word_boundary: bool = False
) -> None:
    global _WORKER_PLAN
    _WORKER_PLAN = ReplacementPlan(
        rules, ignore_case=ignore_case, word_boundary=word_boundary
    )
    atexit.register(_close_worker_db_conns)


@dataclass(frozen=True)
class _DbChunkTask:
    db_path: str
    db_name: str
    table_name: str
    columns: tuple[str, ...]
    row_filter: str
    rowid_range: tuple[int, int] | None


def _plan_db_scan_chunks(
    databases: Sequence[Path], proc_workers: int, *, data_dir: Path | None = None
) -> list[_DbChunkTask]:
    chunks: list[_DbChunkTask] = []
    for db in databases:
        db_label = _db_label(db, data_dir)
        uri = f"{db.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            for table_name, row_filter, columns in _grouped_table_text_columns(connection):
                quoted_table = _quote(table_name)
                try:
                    bounds = connection.execute(
                        f"SELECT MIN(rowid), MAX(rowid) FROM {quoted_table}"
                    ).fetchone()
                except sqlite3.OperationalError:
                    chunks.append(
                        _DbChunkTask(str(db), db_label, table_name, columns, row_filter, None)
                    )
                    continue
                if bounds is None or bounds[0] is None:
                    continue
                min_id, max_id = int(bounds[0]), int(bounds[1])
                span = max_id - min_id + 1
                if span <= _DB_SCAN_ROWID_CHUNK:
                    chunks.append(
                        _DbChunkTask(
                            str(db), db_label, table_name, columns, row_filter, (min_id, max_id)
                        )
                    )
                    continue
                target_chunks = min(256, max(proc_workers * 4, span // _DB_SCAN_ROWID_CHUNK))
                step = max(1, (span + target_chunks - 1) // target_chunks)
                for start in range(min_id, max_id + 1, step):
                    end = min(max_id, start + step - 1)
                    chunks.append(
                        _DbChunkTask(
                            str(db), db_label, table_name, columns, row_filter, (start, end)
                        )
                    )
    return chunks


def _scan_db_chunk_worker(
    task: _DbChunkTask,
) -> tuple[str, list[tuple[str, int, int, dict[str, int], list[str]]]]:
    plan = _WORKER_PLAN
    assert plan is not None
    conn = _WORKER_DB_CONNS.get(task.db_path)
    if conn is None:
        uri = f"{Path(task.db_path).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        _WORKER_DB_CONNS[task.db_path] = conn
    locations = _scan_table_chunk(
        conn,
        task.db_name,
        task.table_name,
        task.columns,
        task.row_filter,
        task.rowid_range,
        plan,
    )
    return f"{task.db_name}:{task.table_name}", locations


def _scan_file_batch(
    paths: list[str],
) -> tuple[int, str, list[tuple[str, int, int, dict[str, int], list[str]]], list[str]]:
    plan = _WORKER_PLAN
    assert plan is not None
    locations: list[tuple[str, int, int, dict[str, int], list[str]]] = []
    errors: list[str] = []
    last_name = ""
    for raw in paths:
        path = Path(raw)
        last_name = path.name
        report = scan_managed_payload(path, plan)
        for item in report.locations:
            locations.append(
                (item.location, item.occurrences, item.values, item.rule_counts, item.samples)
            )
        errors.extend(report.errors)
    return len(paths), last_name, locations, errors


def _scan_job(
    job: ScanJob, plan: ReplacementPlan, *, data_dir: Path | None = None
) -> tuple[str, ScanReport]:
    if job.surface == "database":
        if scan_database is _DEFAULT_SCAN_DATABASE:
            return job.surface, scan_database(job.path, plan, data_dir=data_dir)
        return job.surface, scan_database(job.path, plan)
    return job.surface, scan_managed_payload(job.path, plan)


def _parallel_scan_jobs(
    jobs: Sequence[ScanJob],
    plan: ReplacementPlan,
    *,
    workers: int,
    progress: Progress,
    db_task_id,
    file_task_id,
    summary: RewriteSummary,
    data_dir: Path | None = None,
) -> None:
    """Run a bounded set of read-only scan jobs across all cores and merge on the main thread."""
    if not jobs:
        return
    db_jobs = [job for job in jobs if job.surface == "database"]
    file_jobs = [job for job in jobs if job.surface != "database"]
    proc_workers = min(workers, os.cpu_count() or 4)
    can_parallel_dbs = workers > 1 and scan_database is _DEFAULT_SCAN_DATABASE
    can_parallel_files = workers > 1 and scan_managed_payload is _DEFAULT_SCAN_MANAGED_PAYLOAD
    db_chunks = (
        _plan_db_scan_chunks([job.path for job in db_jobs], proc_workers, data_dir=data_dir)
        if can_parallel_dbs and db_jobs
        else []
    )
    use_process_pool = (
        (can_parallel_files and len(file_jobs) >= _FILE_SCAN_BATCH_SIZE)
        or (can_parallel_dbs and len(db_chunks) >= 4)
    )
    if not use_process_pool:
        pending: dict[concurrent.futures.Future, ScanJob] = {}
        job_iterator = iter(jobs)
        max_pending = max(workers, workers * 4)

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="prompt-rewrite-scan",
        ) as executor:
            for _ in range(min(max_pending, len(jobs))):
                job = next(job_iterator)
                pending[executor.submit(_scan_job, job, plan, data_dir=data_dir)] = job

            while pending:
                done, _not_done = concurrent.futures.wait(
                    pending,
                    timeout=1,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                if not done:
                    continue
                for future in done:
                    job = pending.pop(future)
                    surface, report = future.result()
                    if surface == "database":
                        _merge_report(summary.database_report, report)
                        progress.update(db_task_id, description=f"DB: {_db_label(job.path, data_dir)}")
                        progress.advance(db_task_id)
                    else:
                        _merge_report(summary.file_report, report)
                        if file_task_id is not None:
                            progress.update(file_task_id, description=f"Files: {job.path.name}")
                            progress.advance(file_task_id)
                    try:
                        next_job = next(job_iterator)
                    except StopIteration:
                        continue
                    pending[executor.submit(_scan_job, next_job, plan, data_dir=data_dir)] = next_job
        return

    if can_parallel_dbs:
        if db_chunks:
            progress.update(db_task_id, total=len(db_chunks), completed=0)
        else:
            progress.update(db_task_id, total=1, completed=1, description="DB: done")

    file_batches: list[list[str]] = []
    if can_parallel_files and file_jobs:
        batch_size = max(1, min(_FILE_SCAN_BATCH_SIZE, len(file_jobs) // (proc_workers * 4) or 1))
        file_batches = [
            [str(job.path) for job in file_jobs[i:i + batch_size]]
            for i in range(0, len(file_jobs), batch_size)
        ]

    # Queue DB table chunks first, then file batches, all sharing the same ProcessPoolExecutor.
    proc_work: list[tuple[str, object]] = [
        *(("db_chunk", chunk) for chunk in (db_chunks if can_parallel_dbs else ())),
        *(("file_batch", batch) for batch in file_batches),
    ]
    proc_iter = iter(proc_work)
    thread_jobs: list[ScanJob] = [
        *(db_jobs if not can_parallel_dbs else ()),
        *(file_jobs if not can_parallel_files else ()),
    ]
    max_pending_proc = max(proc_workers, proc_workers * 4)
    start_method = (
        "forkserver"
        if "forkserver" in multiprocessing.get_all_start_methods()
        else "spawn"
    )
    mp_context = multiprocessing.get_context(start_method)
    # loc -> [occ, vals, Counter(rule_counts), list(samples)]
    db_totals: dict[str, list[object]] = {}

    with (
        concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, min(workers, len(thread_jobs) or 1)),
            thread_name_prefix="prompt-rewrite-fallback-scan",
        ) as thread_executor,
        concurrent.futures.ProcessPoolExecutor(
            max_workers=proc_workers,
            mp_context=mp_context,
            initializer=_init_scan_worker,
            initargs=(plan.rules, plan.ignore_case, plan.word_boundary),
        ) as proc_executor,
    ):
        thread_pending: dict[concurrent.futures.Future, ScanJob] = {
            thread_executor.submit(_scan_job, job, plan, data_dir=data_dir): job for job in thread_jobs
        }
        proc_pending: dict[concurrent.futures.Future, str] = {}

        def _submit_next_proc() -> bool:
            try:
                kind, payload = next(proc_iter)
            except StopIteration:
                return False
            if kind == "db_chunk":
                fut = proc_executor.submit(_scan_db_chunk_worker, payload)
            else:
                fut = proc_executor.submit(_scan_file_batch, payload)
            proc_pending[fut] = kind
            return True

        for _ in range(min(max_pending_proc, len(proc_work))):
            _submit_next_proc()

        while thread_pending or proc_pending:
            all_pending = set(thread_pending) | set(proc_pending)
            done, _not_done = concurrent.futures.wait(
                all_pending,
                timeout=1,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                continue
            for future in done:
                if future in thread_pending:
                    job = thread_pending.pop(future)
                    surface, report = future.result()
                    if surface == "database":
                        _merge_report(summary.database_report, report)
                        progress.update(db_task_id, description=f"DB: {_db_label(job.path, data_dir)}")
                        progress.advance(db_task_id)
                    else:
                        _merge_report(summary.file_report, report)
                        if file_task_id is not None:
                            progress.update(file_task_id, description=f"Files: {job.path.name}")
                            progress.advance(file_task_id)
                else:
                    kind = proc_pending.pop(future)
                    if kind == "db_chunk":
                        label, locations = future.result()
                        for loc, occ, vals, rule_counts, samples in locations:
                            entry = db_totals.get(loc)
                            if entry is None:
                                db_totals[loc] = [occ, vals, Counter(rule_counts), list(samples[:3])]
                            else:
                                entry[0] = int(entry[0]) + occ
                                entry[1] = int(entry[1]) + vals
                                entry[2].update(rule_counts)
                                existing_samples: list[str] = entry[3]
                                for sample in samples:
                                    if len(existing_samples) >= 3:
                                        break
                                    if sample not in existing_samples:
                                        existing_samples.append(sample)
                        progress.update(db_task_id, description=f"DB: {label}")
                        progress.advance(db_task_id)
                    else:
                        count, last_name, locations, errors = future.result()
                        for loc, occ, vals, rule_counts, samples in locations:
                            summary.file_report.add(
                                loc, occ, vals, rule_counts=rule_counts, samples=samples
                            )
                        summary.file_report.errors.extend(errors)
                        if file_task_id is not None:
                            progress.update(file_task_id, description=f"Files: {last_name}")
                            progress.advance(file_task_id, advance=count)
                    _submit_next_proc()

    for loc in sorted(db_totals):
        occ, vals, rule_counts, samples = db_totals[loc]
        summary.database_report.add(
            loc, int(occ), int(vals), rule_counts=dict(rule_counts), samples=samples
        )


def fts_tables(connection: sqlite3.Connection) -> list[str]:
    return [
        name for name, sql in connection.execute(
            "SELECT name, sql FROM sqlite_schema WHERE type='table' AND sql IS NOT NULL"
        )
        if re.search(r"\bUSING\s+fts5\s*\(", sql, re.IGNORECASE)
    ]


def _collect_opaque_payloads(
    connection: sqlite3.Connection,
) -> tuple[list[bytes], list[bytes]]:
    """Return (base64_receipt_bytes, binary_blob_bytes) for preserved opaque DB payloads."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'"
        )
    }
    base64_payloads: list[bytes] = []
    if "runtime_jobs" in tables:
        cols = {row[1] for row in connection.execute("PRAGMA table_info(runtime_jobs)")}
        if "receipt" in cols:
            for (raw,) in connection.execute(
                "SELECT receipt FROM runtime_jobs WHERE typeof(receipt) = 'text' AND instr(receipt, 'base64') > 0"
            ):
                try:
                    parsed = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                content = parsed.get("content")
                if not isinstance(content, list):
                    continue
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "image":
                        source = block.get("source")
                        data = source.get("data") if isinstance(source, dict) else None
                        if isinstance(data, str) and data:
                            base64_payloads.append(data.encode("utf-8"))
    binary_blobs: list[bytes] = []
    for table_name, column_name, _is_structural in _iter_classified_columns(connection):
        qc = _quote(column_name)
        qt = _quote(table_name)
        for (blob,) in connection.execute(
            f"SELECT {qc} FROM {qt} WHERE typeof({qc}) = 'blob' AND instr({qc}, x'00') > 0"
        ):
            if blob:
                binary_blobs.append(blob)
    return base64_payloads, binary_blobs


def _opaque_payload_contains_rule(
    connection: sqlite3.Connection,
    rule_old: str,
    plan: ReplacementPlan,
    *,
    encoding: str | None = None,
) -> bool:
    """Return True if rule_old (or a canonical equivalent) appears in an opaque base64 block or binary BLOB."""
    base64_payloads, binary_blobs = _collect_opaque_payloads(connection)
    canon_old = _canonicalize_for_match(rule_old)
    flags = re.IGNORECASE if plan.ignore_case else 0
    canon_pattern = re.compile(
        _rule_pattern_fragment(canon_old, word_boundary=plan.word_boundary),
        flags,
    )
    check_utf8 = encoding in (None, "utf-8", "json-escaped")
    check_utf16_le = encoding in (None, "utf-16-le")
    check_utf16_be = encoding in (None, "utf-16-be")
    if check_utf8:
        for data_bytes in base64_payloads:
            data = data_bytes.decode("utf-8", errors="replace")
            if canon_pattern.search(_canonicalize_for_match(data)) is not None:
                return True
    raw_needles = []
    if check_utf8:
        for form in dict.fromkeys((canon_old, rule_old)):
            nb = form.encode("utf-8")
            if plan.ignore_case:
                nb = nb.lower()
            if nb not in raw_needles:
                raw_needles.append(nb)
    utf16_encs = [
        enc
        for enc, enabled in (("utf-16-le", check_utf16_le), ("utf-16-be", check_utf16_be))
        if enabled
    ]
    for blob in binary_blobs:
        if check_utf8:
            hay_b = blob.lower() if plan.ignore_case else blob
            if any(nb in hay_b for nb in raw_needles):
                return True
            if canon_pattern.search(_canonicalize_for_match(blob.decode("utf-8", errors="replace"))) is not None:
                return True
        for enc in utf16_encs:
            for align in (0, 1):
                aligned = blob[align:]
                aligned = aligned[:len(aligned) & ~1]
                if aligned and canon_pattern.search(
                    _canonicalize_for_match(aligned.decode(enc, errors="replace"))
                ) is not None:
                    return True
    return False


def _bytes_contained_in_payload(
    window: bytes, start_byte: int, end_byte: int, payload: bytes
) -> bool:
    """Return True iff window[start_byte:end_byte] lies strictly within an occurrence of payload in window."""
    matched = window[start_byte:end_byte]
    if not matched or matched not in payload:
        return False
    p_len = len(payload)
    # If the entire payload fits near the hit, require exact byte-range containment.
    if p_len <= 4096:
        search_lo = max(0, end_byte - p_len)
        search_hi = min(len(window), start_byte + p_len)
        pos = window.find(payload, search_lo, search_hi)
        while pos >= 0:
            if pos <= start_byte and end_byte <= pos + p_len:
                return True
            pos = window.find(payload, pos + 1, search_hi)
        return False
    # For large payloads (>4 KiB, e.g. overflow-page BLOBs / large base64 images),
    # check a wider anchored slice containing the match inside payload.
    ctx_left = max(0, start_byte - 16)
    ctx_right = min(len(window), end_byte + 16)
    if ctx_left < start_byte and ctx_right > end_byte:
        if window[ctx_left:ctx_right] in payload:
            return True
    if window[ctx_left:end_byte] in payload and payload.endswith(window[ctx_left:end_byte]):
        return True
    if window[start_byte:ctx_right] in payload and payload.startswith(window[start_byte:ctx_right]):
        return True
    return False


def _hit_in_opaque_payloads(
    window: bytes,
    start_byte: int,
    end_byte: int,
    encoding: str,
    base64_payloads: Sequence[bytes],
    binary_blobs: Sequence[bytes],
) -> bool:
    """Return True if window[start_byte:end_byte] lies strictly inside one of the preserved opaque payloads."""
    if encoding in ("utf-8", "json-escaped"):
        for payload in base64_payloads:
            if _bytes_contained_in_payload(window, start_byte, end_byte, payload):
                return True
    for blob in binary_blobs:
        if _bytes_contained_in_payload(window, start_byte, end_byte, blob):
            return True
    return False


def verify_database(
    path: Path, plan: ReplacementPlan, *, data_dir: Path | None = None
) -> None:
    label = _db_label(path, data_dir)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        remaining = scan_database_connection(connection, plan)
        if remaining.occurrences:
            locs = ", ".join(f"{item.location} ({item.occurrences})" for item in remaining.locations[:5])
            raise RewriteError(f"{label}: {remaining.occurrences} remaining SQLite matches ({locs})")
        structural_by_table: dict[str, list[str]] = defaultdict(list)
        for table_name, column_name, is_structural in _iter_classified_columns(connection):
            if is_structural:
                structural_by_table[table_name].append(column_name)
        may_match = plan.may_match_text
        for table_name, col_names in structural_by_table.items():
            sql, params = _build_table_select_sql(table_name, col_names, "", None)
            for row in connection.execute(sql, params):
                for idx, value in enumerate(row):
                    if value is None:
                        continue
                    if isinstance(value, str):
                        text = value
                    else:
                        decoded = _database_value_text(value)
                        if decoded is None:
                            continue
                        text = decoded[0]
                    if not may_match(text):
                        continue
                    if plan.has_match(text) or structured_text_has_match(text, plan):
                        raise RewriteError(
                            f"{label}: remaining match in structural column {table_name}.{col_names[idx]}"
                        )
        for table in fts_tables(connection):
            quoted = _quote(table)
            if table == "media_text_search":
                hits_by_rule = _media_text_search_hits_by_rule(
                    connection, plan.rules, word_boundary=plan.word_boundary
                )
                for rule in plan.rules:
                    hit_id = hits_by_rule.get(rule.old)
                    if hit_id is not None:
                        raise RewriteError(
                            f"{label}: {table} still returns a target search hit for {rule.old!r} "
                            f"(asset_id={hit_id})"
                        )
            else:
                for rule in plan.rules:
                    phrases = _fts_phrase_queries(rule.old) or [
                        '"' + rule.old.replace('"', '""') + '"'
                    ]
                    for phrase in phrases:
                        found = connection.execute(
                            f"SELECT rowid FROM {quoted} WHERE {quoted} MATCH ? LIMIT 1", (phrase,)
                        ).fetchone()
                        if found:
                            raise RewriteError(
                                f"{label}: {table} still returns a target search hit for {rule.old!r} "
                                f"(rowid={found[0]})"
                            )
        for obj_type, obj_name, sql in connection.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
        ):
            if plan.has_match(sql):
                raise RewriteError(
                    f"{label}: remaining match in SQLite schema definition ({obj_type} {obj_name})"
                )
        db_encoding = str(connection.execute("PRAGMA encoding").fetchone()[0]).lower()
        utf16_mode: bool | str = (
            "utf-16-le"
            if "utf-16le" in db_encoding
            else ("utf-16-be" if "utf-16be" in db_encoding else ("utf-16" in db_encoding))
        )
        opaque_cache: tuple[list[bytes], list[bytes]] | None = None

        def _is_exempt(
            _rule_old: str, encoding: str, window: bytes, start_byte: int, end_byte: int
        ) -> bool:
            nonlocal opaque_cache
            if opaque_cache is None:
                opaque_cache = _collect_opaque_payloads(connection)
            base64_payloads, binary_blobs = opaque_cache
            if not base64_payloads and not binary_blobs:
                return False
            return _hit_in_opaque_payloads(
                window, start_byte, end_byte, encoding, base64_payloads, binary_blobs
            )

        raw_hit = raw_match_detail(
            path, plan, check_utf16_canonical=utf16_mode, is_exempt_hit=_is_exempt
        )
        if raw_hit is not None:
            rule_old, encoding, byte_offset, snippet = raw_hit
            raise RewriteError(
                f"{label}: target bytes remain after vacuum for {rule_old!r} "
                f"({encoding} at offset {byte_offset}: {snippet}) (possibly a structural value)"
            )


def _library_search_hit_id(connection: sqlite3.Connection, term: str) -> int | None:
    from sqlalchemy import select
    from sqlalchemy.dialects import sqlite
    from database import Asset, AssetRevision, MediaItem
    from utils.query_builder import asset_text_predicate

    if not any(character.isalnum() for character in term):
        return None
    query = (
        select(Asset.id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
        .where(Asset.deleted_at.is_(None), asset_text_predicate(term, asset_join=True))
        .limit(1)
        .compile(dialect=sqlite.dialect(), compile_kwargs={"render_postcompile": True})
    )
    row = connection.execute(
        str(query), tuple(query.params[key] for key in query.positiontup)
    ).fetchone()
    return int(row[0]) if row is not None else None


def library_search_hit(connection: sqlite3.Connection, term: str) -> bool:
    return _library_search_hit_id(connection, term) is not None


def raw_match_detail(
    path: Path,
    plan: ReplacementPlan,
    *,
    check_utf16_canonical: bool | str | None = None,
    is_exempt_hit: Callable[[str, str, bytes, int, int], bool] | None = None,
) -> tuple[str, str, int, str] | None:
    """Return (rule_old, encoding, byte_offset, snippet) for the first non-exempt canonical match, or None."""
    file_size = path.stat().st_size
    if not file_size:
        return None
    specs: list[tuple[bytes, str, str]] = []
    seen: set[bytes] = set()
    for rule, canon_old in zip(plan._ordered, plan._ordered_canon):
        for form in dict.fromkeys((canon_old, rule.old)):
            candidates = (
                (form.encode("utf-8"), "utf-8"),
                (form.encode("utf-16-le"), "utf-16-le"),
                (form.encode("utf-16-be"), "utf-16-be"),
                (json.dumps(form, ensure_ascii=True)[1:-1].encode("ascii"), "json-escaped"),
            )
            for needle, encoding in candidates:
                key = needle.lower() if plan.ignore_case else needle
                if key not in seen:
                    seen.add(key)
                    specs.append((key, rule.old, encoding))
    max_match_bytes = max(
        max(len(needle) for needle, _, _ in specs),
        max(len(lit) for lit in plan._literals) * 24,
    )
    left_guard = 32
    right_guard = 32
    overlap = max_match_bytes + left_guard + right_guard + 16

    if isinstance(check_utf16_canonical, str):
        utf16_encodings: tuple[str, ...] = (check_utf16_canonical,)
        utf16_require_evidence = False
    elif check_utf16_canonical is True:
        utf16_encodings = ("utf-16-le", "utf-16-be")
        utf16_require_evidence = False
    elif check_utf16_canonical is False:
        utf16_encodings = ()
        utf16_require_evidence = False
    else:
        utf16_encodings = ("utf-16-le", "utf-16-be")
        utf16_require_evidence = True

    def _confirm_raw_candidate(
        buf: bytes,
        pos: int,
        needle_len: int,
        encoding: str,
        rule_old: str,
        *,
        window_bs_parity: int = 0,
    ) -> tuple[int, int] | None:
        """Confirm a raw byte candidate against the canonical matcher and return exact (start_byte, end_byte)."""
        if encoding in ("utf-16-le", "utf-16-be"):
            align = pos % 2
            left_start = max(align, pos - 32)
            if (left_start - align) % 2:
                left_start += 1
            right_end = min(len(buf), pos + needle_len + 32)
            # Extend past long trailing combining-mark runs in UTF-16.
            while right_end + 2 <= len(buf) and right_end - (pos + needle_len) < 4096:
                nxt_ch = buf[right_end:right_end + 2].decode(encoding, errors="replace")
                if nxt_ch and (not nxt_ch.isascii() or nxt_ch == "\\"):
                    right_end += 2
                else:
                    break
            if (right_end - (pos + needle_len)) % 2:
                right_end -= 1
            left_text = buf[left_start:pos].decode(encoding, errors="replace")
            match_text = buf[pos:pos + needle_len].decode(encoding, errors="replace")
            right_text = buf[pos + needle_len:right_end].decode(encoding, errors="replace")
            combined = left_text + match_text + right_text
            m_start = len(left_text)
            m_end = m_start + len(match_text)
            for _r, hit_start, hit_end in plan.iter_matches(combined, rule_old=rule_old):
                if hit_start < m_end and hit_end > m_start:
                    c_start = left_start + len(combined[:hit_start].encode(encoding))
                    c_end = left_start + len(combined[:hit_end].encode(encoding))
                    return c_start, c_end
            return None

        # For JSON-escaped needles beginning with '\', an odd run of preceding backslashes
        # means the leading '\' is itself escaped regardless of how long the run is.
        if encoding == "json-escaped" and pos < len(buf) and buf[pos] == 0x5C:
            bs = 0
            p = pos - 1
            while p >= 0 and buf[p] == 0x5C:
                bs += 1
                p -= 1
            if p < 0:
                bs += window_bs_parity
            if bs % 2 == 1:
                return None

        left_start = max(0, pos - 32)
        # Preserve exact backslash parity at the left slice edge across arbitrary runs.
        slice_bs_parity = 0
        if buf[left_start] == 0x5C:
            bs_before = 0
            p = left_start - 1
            while p >= 0 and buf[p] == 0x5C:
                bs_before += 1
                p -= 1
            if p < 0:
                bs_before += window_bs_parity
            slice_bs_parity = bs_before % 2
        right_end = min(len(buf), pos + needle_len + 32)
        # Extend past long runs of combining marks or \uXXXX escapes so NFKC reordering
        # cannot be truncated by a fixed 32-byte window.
        while right_end < len(buf) and right_end - (pos + needle_len) < 4096:
            b = buf[right_end]
            if b >= 0x80:
                right_end += 1
            elif buf[right_end:right_end + 2] == b"\\u" and right_end + 6 <= len(buf):
                right_end += 6
            else:
                break
        slice_bytes = buf[left_start:right_end]
        left_raw = buf[left_start:pos].decode("utf-8", errors="replace")
        match_raw = buf[pos:pos + needle_len].decode("utf-8", errors="replace")
        right_raw = buf[pos + needle_len:right_end].decode("utf-8", errors="replace")
        combined_raw = left_raw + match_raw + right_raw
        m_char_start = len(left_raw)
        m_char_end = m_char_start + len(match_raw)
        unescaped, starts, ends = _unescape_json_escapes_with_map(
            combined_raw,
            include_control_escapes=(encoding == "json-escaped"),
            leading_bs_parity=slice_bs_parity,
        )
        for _r, hit_start, hit_end in plan.iter_matches(unescaped, rule_old=rule_old):
            if hit_start >= len(starts) or hit_end <= 0:
                continue
            src_start = starts[hit_start]
            src_end = ends[min(hit_end - 1, len(ends) - 1)]
            if src_start < m_char_end and src_end > m_char_start:
                c_start = left_start + _utf8_char_to_byte_offset(slice_bytes, src_start)
                c_end = left_start + _utf8_char_to_byte_offset(slice_bytes, src_end)
                return c_start, c_end
        return None

    def _format_raw_snippet(text: str, start: int, end: int) -> str:
        left = max(0, start - 32)
        right = min(len(text), end + 32)
        return (
            text[left:right]
            .replace("\x00", "\\0")
            .replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )

    chunk_size = 4 * 1024 * 1024
    fd, _size, times = _open_scan_fd(path)
    try:
        tail = b""
        tail_bs_parity = 0
        offset = 0
        has_utf16_bom = False
        while offset < file_size:
            chunk = _pread_exact(fd, min(chunk_size, file_size - offset), offset)
            if not chunk:
                break
            if offset == 0 and len(chunk) >= 2 and chunk[:2] in (b"\xff\xfe", b"\xfe\xff"):
                has_utf16_bom = True
            window_start = offset - len(tail)
            offset += len(chunk)
            has_more = offset < file_size
            window = tail + chunk
            window_bs_parity = tail_bs_parity
            safe_start_byte = left_guard if window_start > 0 else 0
            safe_end_byte = len(window) - right_guard if has_more else len(window)
            haystack = window.lower() if plan.ignore_case else window
            for needle, rule_old, encoding in specs:
                search_from = 0
                while True:
                    pos = haystack.find(needle, search_from)
                    if pos < 0:
                        break
                    end_pos = pos + len(needle)
                    if pos < safe_start_byte or (has_more and end_pos > safe_end_byte):
                        search_from = pos + 1
                        continue
                    confirmed = _confirm_raw_candidate(
                        window,
                        pos,
                        len(needle),
                        encoding,
                        rule_old,
                        window_bs_parity=window_bs_parity,
                    )
                    if confirmed is None:
                        search_from = pos + 1
                        continue
                    c_start, c_end = confirmed
                    if c_start < safe_start_byte or (has_more and c_end > safe_end_byte):
                        search_from = pos + 1
                        continue
                    if is_exempt_hit is not None and is_exempt_hit(
                        rule_old, encoding, window, c_start, c_end
                    ):
                        search_from = pos + 1
                        continue
                    left = max(0, c_start - 32)
                    right = min(len(window), c_end + 32)
                    decode_enc = encoding if encoding in ("utf-8", "utf-16-le", "utf-16-be") else "utf-8"
                    raw_slice = window[left:right]
                    snippet = raw_slice.decode(decode_enc, errors="replace")
                    snippet = (
                        snippet.replace("\x00", "\\0")
                        .replace("\r", "\\r")
                        .replace("\n", "\\n")
                        .replace("\t", "\\t")
                    )
                    return rule_old, encoding, window_start + c_start, snippet

            decoded_utf8: str | None = None
            if not window.isascii() or (plan.ignore_case and plan._has_non_ascii):
                decoded_utf8 = window.decode("utf-8", errors="replace")
                for matched_rule, start, end in plan.iter_matches(decoded_utf8):
                    byte_pos = _utf8_char_to_byte_offset(window, start)
                    end_byte = _utf8_char_to_byte_offset(window, end)
                    if byte_pos < safe_start_byte or (has_more and end_byte > safe_end_byte):
                        continue
                    if b"\\u" in window[max(0, byte_pos - 16):min(len(window), end_byte + 64)]:
                        confirmed = _confirm_raw_candidate(
                            window,
                            byte_pos,
                            end_byte - byte_pos,
                            "utf-8",
                            matched_rule,
                            window_bs_parity=window_bs_parity,
                        )
                        if confirmed is None:
                            continue
                        byte_pos, end_byte = confirmed
                    if is_exempt_hit is not None and is_exempt_hit(
                        matched_rule, "utf-8", window, byte_pos, end_byte
                    ):
                        continue
                    return (
                        matched_rule,
                        "utf-8",
                        window_start + byte_pos,
                        _format_raw_snippet(decoded_utf8, start, end),
                    )
            has_json_backslash = window.find(b"\\") >= 0
            needs_json_unescape = False
            if has_json_backslash:
                if plan._has_json_escapable:
                    needs_json_unescape = True
                elif window.find(b"\\u") >= 0:
                    low_bytes = haystack if plan.ignore_case else window.lower()
                    if (
                        any(low_bytes.find(prefix) >= 0 for prefix in plan._rule_u_prefixes_bytes)
                        and any(low_bytes.find(esc) >= 0 for esc in plan._rule_u_escapes_bytes)
                    ):
                        needs_json_unescape = True
            if needs_json_unescape:
                if decoded_utf8 is None:
                    decoded_utf8 = window.decode("utf-8", errors="replace")
                unescaped, starts, ends = _unescape_json_escapes_with_map(
                    decoded_utf8,
                    include_control_escapes=True,
                    leading_bs_parity=window_bs_parity,
                )
                for matched_rule, start, end in plan.iter_matches(unescaped):
                    if start >= len(starts) or end <= 0:
                        continue
                    src_start = starts[start]
                    src_end = ends[min(end - 1, len(ends) - 1)]
                    byte_pos = _utf8_char_to_byte_offset(window, src_start)
                    end_byte = _utf8_char_to_byte_offset(window, src_end)
                    if byte_pos < safe_start_byte or (has_more and end_byte > safe_end_byte):
                        continue
                    if is_exempt_hit is not None and is_exempt_hit(
                        matched_rule, "json-escaped", window, byte_pos, end_byte
                    ):
                        continue
                    return (
                        matched_rule,
                        "json-escaped",
                        window_start + byte_pos,
                        _format_raw_snippet(unescaped, start, end),
                    )
            if utf16_encodings and (
                not utf16_require_evidence or has_utf16_bom or window.find(b"\x00") >= 0
            ):
                for encoding in utf16_encodings:
                    for align in (0, 1):
                        aligned = window[align:]
                        aligned = aligned[:len(aligned) & ~1]
                        if not aligned:
                            continue
                        decoded_u16 = aligned.decode(encoding, errors="replace")
                        for matched_rule, start, end in plan.iter_matches(decoded_u16):
                            byte_pos = align + len(decoded_u16[:start].encode(encoding))
                            end_byte = align + len(decoded_u16[:end].encode(encoding))
                            if byte_pos < safe_start_byte or (has_more and end_byte > safe_end_byte):
                                continue
                            if is_exempt_hit is not None and is_exempt_hit(
                                matched_rule, encoding, window, byte_pos, end_byte
                            ):
                                continue
                            return (
                                matched_rule,
                                encoding,
                                window_start + byte_pos,
                                _format_raw_snippet(decoded_u16, start, end),
                            )
                        if "\\" in decoded_u16 and plan._has_json_escape_candidate(decoded_u16):
                            unescaped_u16, starts_u16, ends_u16 = _unescape_json_escapes_with_map(
                                decoded_u16, include_control_escapes=True
                            )
                            for matched_rule, start, end in plan.iter_matches(unescaped_u16):
                                if start >= len(starts_u16) or end <= 0:
                                    continue
                                src_start = starts_u16[start]
                                src_end = ends_u16[min(end - 1, len(ends_u16) - 1)]
                                byte_pos = align + len(decoded_u16[:src_start].encode(encoding))
                                end_byte = align + len(decoded_u16[:src_end].encode(encoding))
                                if byte_pos < safe_start_byte or (has_more and end_byte > safe_end_byte):
                                    continue
                                if is_exempt_hit is not None and is_exempt_hit(
                                    matched_rule, encoding, window, byte_pos, end_byte
                                ):
                                    continue
                                return (
                                    matched_rule,
                                    encoding,
                                    window_start + byte_pos,
                                    _format_raw_snippet(unescaped_u16, start, end),
                                )
            if overlap > 1:
                tail_start = max(0, len(window) - overlap)
                bs_before_tail = 0
                p = tail_start - 1
                while p >= 0 and window[p] == 0x5C:
                    bs_before_tail += 1
                    p -= 1
                if p < 0:
                    bs_before_tail += window_bs_parity
                tail_bs_parity = bs_before_tail % 2
                tail = window[tail_start:]
            else:
                tail = b""
                tail_bs_parity = 0
        return None
    finally:
        os.close(fd)
        if times is not None and _file_times_ns(path)[0] != times[0]:
            _restore_file_times(path, times)


def raw_match(path: Path, plan: ReplacementPlan) -> bool:
    """Look for literal text in opaque payloads without reading them into memory."""
    return raw_match_detail(path, plan) is not None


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


_MP4_CONTAINER_BOXES = frozenset({b"moov", b"trak", b"mdia"})
_MP4_SKIP_SUBBOXES = frozenset({
    b"mvhd", b"tkhd", b"mdhd", b"edts", b"minf", b"stbl", b"iods", b"mvex",
})


def _mp4_container_may_match(data: bytes, plan: ReplacementPlan, *, depth: int = 0) -> bool:
    """Walk MP4 moov/trak/mdia sub-boxes, skipping binary sample tables (minf/stbl)."""
    if depth > 4:
        return plan.bytes_may_match(data, is_text=False)
    offset = 0
    total_len = len(data)
    while offset < total_len:
        if offset + 8 > total_len:
            return True
        size, box_type = struct.unpack(">I4s", data[offset:offset + 8])
        header_len = 8
        if size == 1:
            if offset + 16 > total_len:
                return True
            size = struct.unpack(">Q", data[offset + 8:offset + 16])[0]
            header_len = 16
        elif size == 0:
            size = total_len - offset
        if size < header_len or offset + size > total_len:
            return True
        if box_type == b"cmov":
            return True
        if box_type not in _MP4_SKIP_SUBBOXES:
            payload = data[offset + header_len:offset + size]
            if box_type in _MP4_CONTAINER_BOXES:
                if _mp4_container_may_match(payload, plan, depth=depth + 1):
                    return True
            elif plan.bytes_may_match(payload, is_text=False):
                return True
        offset += size
    return False


def _mp4_may_match_fd(fd: int, file_size: int, head_buf: bytes, plan: ReplacementPlan) -> bool:
    """Fast ISO BMFF box scan using pread that skips mdat and sample tables before ffprobe.

    Returns True whenever metadata boxes may contain a match (or boxes are
    compressed/malformed/oversized) so ffprobe remains authoritative.
    """
    offset = 0
    while offset < file_size:
        if offset + 8 > file_size:
            return True
        header = _read_at(fd, head_buf, offset, 8)
        if len(header) != 8:
            return True
        size, box_type = struct.unpack(">I4s", header)
        header_len = 8
        if size == 1:
            if offset + 16 > file_size:
                return True
            ext = _read_at(fd, head_buf, offset + 8, 8)
            if len(ext) != 8:
                return True
            size = struct.unpack(">Q", ext)[0]
            header_len = 16
        elif size == 0:
            size = file_size - offset
        if size < header_len or offset + size > file_size:
            return True
        payload_len = size - header_len
        if box_type not in (b"mdat", b"free", b"skip", b"wide", b"ftyp"):
            if payload_len > _MP4_SCAN_MAX_BOX_BYTES:
                return True
            payload = _read_at(fd, head_buf, offset + header_len, payload_len)
            if len(payload) != payload_len:
                return True
            if box_type == b"moov":
                if _mp4_container_may_match(payload, plan):
                    return True
            elif b"cmov" in payload or plan.bytes_may_match(payload, is_text=False):
                return True
        offset += size
    return False


def inspect_or_stage_file(path: Path, plan: ReplacementPlan, destination: Path | None = None) -> int:
    if destination is None:
        fd, file_size, times = _open_scan_fd(path)
        needs_ffprobe = False
        try:
            try:
                head_buf = _pread_exact(fd, min(file_size, 65536), 0)
                header = head_buf[:16]
                if header[4:8] == b"ftyp":
                    needs_ffprobe = _mp4_may_match_fd(fd, file_size, head_buf, plan)
                    if not needs_ffprobe:
                        return 0
                elif header.startswith(PNG_HEADER):
                    return _scan_png_fd(fd, file_size, head_buf, plan)
                elif header.startswith(JPEG_HEADER):
                    return _scan_jpeg_fd(fd, file_size, head_buf, plan)
                elif path.suffix.lower() in TEXT_SUFFIXES:
                    data = head_buf if file_size <= len(head_buf) else _pread_exact(fd, file_size, 0)
                    return rewrite_payload_bytes(data, path, plan)[1]
                elif header and all(byte in b"\t\n\r" or 32 <= byte < 127 or byte >= 128 for byte in header):
                    if _database_value_text(head_buf[:4096]) is not None:
                        if file_size <= len(head_buf):
                            may_match = plan.bytes_may_match(head_buf, is_text=True)
                        else:
                            with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as mm:
                                may_match = plan.bytes_may_match(mm, is_text=True)
                        if may_match:
                            data = head_buf if file_size <= len(head_buf) else _pread_exact(fd, file_size, 0)
                            decoded = _database_value_text(data)
                            if decoded is not None:
                                return sum(rewrite_structured_text(decoded[0], plan)[1].values())
                    return 0
                else:
                    return 0
            finally:
                os.close(fd)
            if needs_ffprobe:
                if times is None:
                    times = _file_times_ns(path)
                return mp4_metadata(path, plan)[1]
            return 0
        finally:
            if times is not None and _file_times_ns(path)[0] != times[0]:
                _restore_file_times(path, times)

    header = read_prefix(path)
    if header[4:8] == b"ftyp":
        options, count = mp4_metadata(path, plan)
        if count:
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
        if count:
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
                if counts:
                    destination.write_bytes(rewritten.encode("utf-8"))
                    _restore_file_times(destination, times)
                return sum(counts.values())
    return 0


def _collect_file_match_details(
    path: Path, plan: ReplacementPlan
) -> tuple[dict[str, int], list[str]]:
    """Collect per-rule counts and sample snippets for a matched file (called only when count > 0)."""
    rule_counts: Counter[str] = Counter()
    samples: list[str] = []

    def _record(label: str, text: str) -> None:
        counts = rewrite_structured_text(text, plan)[1]
        if not counts:
            return
        rule_counts.update(counts)
        if len(samples) < 3:
            for rule_old in counts:
                found = _find_rule_snippet_in_text(text, plan, rule_old=rule_old)
                if found is not None:
                    entry = f"{rule_old} ({label}): {found[1]}"
                    if entry not in samples:
                        samples.append(entry)
                        if len(samples) >= 3:
                            break

    fd, file_size, times = _open_scan_fd(path)
    try:
        head_buf = _pread_exact(fd, min(file_size, 65536), 0)
        header = head_buf[:16]
        if header.startswith(PNG_HEADER):
            offset = len(PNG_HEADER)
            while offset < file_size:
                if offset + 12 > file_size:
                    break
                chunk_header = _read_at(fd, head_buf, offset, 8)
                if len(chunk_header) != 8:
                    break
                length, chunk_type = struct.unpack(">I4s", chunk_header)
                end = offset + 12 + length
                if end > file_size:
                    break
                if chunk_type in (b"IDAT", b"IEND"):
                    break
                if chunk_type in _PNG_METADATA_CHUNKS:
                    payload = _read_at(fd, head_buf, offset + 8, length)
                    if chunk_type == b"tEXt" and b"\x00" in payload:
                        kw, txt = payload.split(b"\x00", 1)
                        label = f"tEXt[{kw.decode('latin-1', errors='replace')}]"
                        _record(label, kw.decode("latin-1", errors="replace"))
                        _record(label, txt.decode("utf-8", errors="replace"))
                    elif chunk_type == b"zTXt" and b"\x00" in payload:
                        kw, comp = payload.split(b"\x00", 1)
                        if comp and comp[0] == 0:
                            label = f"zTXt[{kw.decode('latin-1', errors='replace')}]"
                            _record(label, kw.decode("latin-1", errors="replace"))
                            _record(label, zlib.decompress(comp[1:]).decode("utf-8", errors="replace"))
                    elif chunk_type == b"iTXt" and b"\x00" in payload:
                        kw, rem = payload.split(b"\x00", 1)
                        if len(rem) >= 2:
                            flag, rest = rem[:1], rem[2:]
                            parts = rest.split(b"\x00", 2)
                            if len(parts) == 3:
                                txt = zlib.decompress(parts[2]) if flag == b"\x01" else parts[2]
                                label = f"iTXt[{kw.decode('latin-1', errors='replace')}]"
                                _record(label, kw.decode("latin-1", errors="replace"))
                                _record(label, parts[1].decode("utf-8", errors="replace"))
                                _record(label, txt.decode("utf-8", errors="replace"))
                    elif chunk_type == b"eXIf":
                        _record("eXIf", payload.decode("utf-8", errors="ignore"))
                offset = end
        elif header.startswith(JPEG_HEADER):
            offset = len(JPEG_HEADER)
            while offset < file_size:
                b0 = _read_at(fd, head_buf, offset, 1)
                if not b0 or b0[0] != 0xFF:
                    break
                offset += 1
                marker = 0
                while True:
                    nxt = _read_at(fd, head_buf, offset, 1)
                    if not nxt:
                        marker = 0xDA
                        break
                    offset += 1
                    if nxt[0] != 0xFF:
                        marker = nxt[0]
                        break
                if marker == 0xDA:
                    break
                if marker in {0x01, *range(0xD0, 0xDA)}:
                    continue
                raw_len = _read_at(fd, head_buf, offset, 2)
                if len(raw_len) != 2:
                    break
                length = struct.unpack(">H", raw_len)[0]
                if length < 2 or offset + length > file_size:
                    break
                if marker in (0xE1, 0xFE):
                    payload = _read_at(fd, head_buf, offset + 2, length - 2)
                    label = "JPEG-COM" if marker == 0xFE else "JPEG-APP1"
                    _record(label, payload.decode("utf-8", errors="ignore"))
                offset += length
        elif header[4:8] != b"ftyp":
            data = head_buf if file_size <= len(head_buf) else _pread_exact(fd, file_size, 0)
            decoded = _database_value_text(data)
            if decoded is not None:
                _record("text", decoded[0])
    except Exception:
        pass
    finally:
        os.close(fd)
        if times is not None and _file_times_ns(path)[0] != times[0]:
            _restore_file_times(path, times)
    return dict(rule_counts), samples


def scan_managed_payload(path: Path, plan: ReplacementPlan) -> ScanReport:
    report = ScanReport()
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RewriteError(f"Symlink inside managed payload {path.name}")
    if stat.S_ISREG(st.st_mode):
        count = inspect_or_stage_file(path, plan)
        if count:
            rule_counts, samples = _collect_file_match_details(path, plan)
            report.add(str(path), count, rule_counts=rule_counts, samples=samples)
        return report
    for member in payload_members(path):
        count = inspect_or_stage_file(member, plan)
        if count:
            rule_counts, samples = _collect_file_match_details(member, plan)
            report.add(str(path), count, rule_counts=rule_counts, samples=samples)
    return report


_DEFAULT_SCAN_MANAGED_PAYLOAD = scan_managed_payload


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
        if path == root or not path.is_relative_to(root) or path.parent.resolve() != path.parent:
            raise RewriteError("Managed media has a compatibility path outside its library")
        if path.is_dir() and not path.is_symlink():
            raise RewriteError("Managed media has a directory compatibility path that cannot be relinked safely")
        for ancestor in (path.parent, *path.parent.parents):
            if (ancestor.exists() or ancestor.is_symlink()) and not ancestor.is_dir():
                raise RewriteError("Managed media has a compatibility path beneath a non-directory")
            if ancestor == root:
                break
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


def _stage_managed_object(
    obj: ManagedObject, stage_root: Path, plan: ReplacementPlan
) -> tuple[Path, str]:
    if _payload_hash(obj.path) != Path(obj.key).name:
        raise RewriteError(f"Managed source hash mismatch: {obj.path.name}")
    staged = stage_root / f"{obj.storage_id}-{obj.path.name}"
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
    digest = _payload_hash(staged)
    new_key = object_key(digest)
    destination = managed_path(obj.database, new_key)
    if destination == obj.path:
        raise RewriteError("Managed rewrite produced the original hash")
    if destination.exists() and _payload_hash(destination) != digest:
        raise RewriteError(f"Managed destination hash mismatch: {digest}")
    return staged, new_key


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


def _prepare_managed_objects(
    matches: Sequence[ManagedObject],
    data_dir: Path,
    plan: ReplacementPlan,
    stack: ExitStack,
) -> list[tuple[ManagedObject, Path]]:
    """Stage matched objects and validate both source and destination before mutating DBs."""
    by_db: dict[Path, list[ManagedObject]] = defaultdict(list)
    for obj in matches:
        by_db[obj.database].append(obj)
    prepared: list[tuple[ManagedObject, Path]] = []
    for database, db_objects in by_db.items():
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            has_sidecars = "media_sidecars" in tables
            for obj in db_objects:
                if has_sidecars and connection.execute(
                    "SELECT 1 FROM media_sidecars WHERE storage_object_id=? LIMIT 1",
                    (obj.storage_id,),
                ).fetchone():
                    raise RewriteError(
                        f"Matched object is used as an opaque companion; it cannot be rewritten safely: {obj.path.name}"
                    )
                compat_paths(connection, database, obj.storage_id, data_dir)
            stage_root = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(
                        prefix=".prompt-rewrite-", dir=database.parent / "objects"
                    )
                )
            )
            for obj in db_objects:
                staged, new_key = _stage_managed_object(obj, stage_root, plan)
                target = connection.execute(
                    "SELECT id FROM storage_objects WHERE object_key=?", (new_key,)
                ).fetchone()
                if target:
                    compat_paths(connection, database, target[0], data_dir)
                prepared.append((obj, staged))
    return prepared


def run_rewrite(
    data_dir: Path,
    plan: ReplacementPlan,
    *,
    apply: bool,
    cache_dir: Path | None = None,
    backup_dir: Path | None = None,
    console: Console | None = None,
    workers: int = DEFAULT_SCAN_WORKERS,
    profiles: Sequence[str] | None = None,
    exclude_profiles: Sequence[str] | None = None,
) -> RewriteSummary:
    console = console or Console()
    data_dir = data_dir.expanduser().resolve()
    cache_dir = cache_dir.expanduser().resolve() if cache_dir else None
    all_databases = discover_databases(data_dir)
    if not all_databases:
        raise RewriteError("No profile databases found")
    databases, selected_profiles, skipped_profiles = filter_databases_by_profiles(
        all_databases,
        data_dir,
        profiles=profiles,
        exclude_profiles=exclude_profiles,
    )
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
    summary = RewriteSummary(
        selected_profiles=selected_profiles,
        skipped_profiles=skipped_profiles,
    )
    with _new_progress(console) as progress:
        db_task = progress.add_task("Scanning databases", total=len(databases))
        file_task = (
            progress.add_task("Scanning media files", total=len(objects))
            if objects
            else None
        )
        _parallel_scan_jobs(
            jobs,
            plan,
            workers=workers,
            progress=progress,
            db_task_id=db_task,
            file_task_id=file_task,
            summary=summary,
            data_dir=data_dir,
        )
    if not apply:
        _phase(console, "Checking preflight blockers...")
        summary.preflight_blockers = _collect_preserved_db_blockers(
            databases, plan, data_dir=data_dir, workers=workers
        )
        return summary

    matching_paths = {Path(item.location) for item in summary.file_report.locations}
    matches = [obj for obj in objects if obj.path in matching_paths]
    _assert_no_preserved_db_matches(databases, plan, data_dir=data_dir, workers=workers)
    path_renames, rename_blockers = _collect_path_rename_plan(
        databases, plan, data_dir=data_dir
    )
    if rename_blockers:
        raise RewriteError("\n".join(rename_blockers))
    with ExitStack() as stack:
        prepared = _prepare_managed_objects(matches, data_dir, plan, stack)
        if backup_dir is not None:
            backup_databases(databases, data_dir=data_dir, backup_dir=backup_dir)
            in_data_renames = {
                old_p for old_p, _new_p in path_renames if old_p.is_relative_to(data_dir)
            }
            backup_files(matching_paths | in_data_renames, data_dir=data_dir, backup_dir=backup_dir)
        advance = _new_progress(console)
        with advance:
            task = advance.add_task(
                "Rewriting SQLite and matching objects",
                total=len(databases) + len(prepared) + (1 if path_renames else 0),
            )
            for database in databases:
                rewrite_database(database, plan, vacuum=False)
                advance.advance(task)
            if path_renames:
                _apply_path_renames(path_renames)
                advance.advance(task)
            for obj, staged in prepared:
                rekey_managed_object(obj, staged, data_dir)
                advance.advance(task)
    if cache_dir is not None:
        for name in ("generation-transfers", "provider-assets", "drag_snapshots"):
            remove_payload(cache_dir / name)

    _phase(console, "Verifying SQLite search, database bytes, and managed metadata.")
    for database in databases:
        vacuum_database(database)
        verify_database(database, plan, data_dir=data_dir)
    # Unchanged objects have already been checked by the read-only pass.
    return summary


def _print_summary(
    console: Console,
    summary: RewriteSummary,
    *,
    apply: bool,
    plan: ReplacementPlan | None = None,
) -> None:
    rule_totals: Counter[str] = Counter()
    rule_locations: dict[str, Counter[str]] = defaultdict(Counter)
    rule_samples: dict[str, list[str]] = defaultdict(list)
    for report in (summary.database_report, summary.file_report):
        for item in report.locations:
            for rule_old, count in item.rule_counts.items():
                rule_totals[rule_old] += count
                rule_locations[rule_old][item.location] += count
            for sample in item.samples:
                if ": " in sample:
                    prefix, _rest = sample.split(": ", 1)
                    rule_key = prefix.split(" (", 1)[0]
                    if len(rule_samples[rule_key]) < 3 and sample not in rule_samples[rule_key]:
                        rule_samples[rule_key].append(sample)

    if rule_totals:
        rule_map = {r.old: r.new for r in plan.rules} if plan is not None else {}
        rule_table = Table(title="Per-rule breakdown")
        rule_table.add_column("Rule")
        rule_table.add_column("Occurrences", justify="right")
        rule_table.add_column("Top locations")
        for rule_old, total in rule_totals.most_common():
            label = (
                f"{rule_old!r} -> {rule_map[rule_old]!r}"
                if rule_old in rule_map
                else repr(rule_old)
            )
            top_locs = "\n".join(
                f"{loc} ({cnt})" for loc, cnt in rule_locations[rule_old].most_common(4)
            )
            rule_table.add_row(
                rich_escape(label),
                str(total),
                rich_escape(top_locs),
            )
        console.print(rule_table)

        sample_lines: list[str] = []
        for rule_old, _total in rule_totals.most_common():
            shown = 0
            for report in (summary.database_report, summary.file_report):
                for item in report.locations:
                    if rule_old not in item.rule_counts:
                        continue
                    for sample in item.samples:
                        prefix = sample.split(": ", 1)[0].split(" (", 1)[0]
                        if prefix != rule_old:
                            continue
                        sample_lines.append(f"{rule_old!r} in {item.location}: {sample.split(': ', 1)[1]}")
                        shown += 1
                        break
                    if shown >= 3:
                        break
                if shown >= 3:
                    break
        if sample_lines:
            console.print("[bold]Sample matches (up to 3 per rule):[/bold]")
            for line in sample_lines:
                console.print(f"  • {rich_escape(line)}")

    table = Table(title="Prompt history rewrite" if apply else "Prompt history rewrite dry run")
    table.add_column("Surface")
    table.add_column("Location")
    table.add_column("Rules")
    table.add_column("Values", justify="right")
    table.add_column("Occurrences", justify="right")
    for surface, report in (
        ("database", summary.database_report),
        ("file/media", summary.file_report),
    ):
        for item in report.locations:
            rules_text = (
                ", ".join(
                    f"{k!r} ({v})"
                    for k, v in sorted(item.rule_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
                )
                if item.rule_counts
                else "—"
            )
            table.add_row(
                surface,
                rich_escape(item.location),
                rich_escape(rules_text),
                str(item.values),
                str(item.occurrences),
            )
    if not summary.occurrences:
        table.add_row("—", "No matches", "—", "0", "0")
    console.print(table)
    if summary.selected_profiles or summary.skipped_profiles:
        selected_text = (
            ", ".join(summary.selected_profiles) if summary.selected_profiles else "(root only)"
        )
        if summary.skipped_profiles:
            skipped_text = ", ".join(summary.skipped_profiles)
            console.print(
                f"Profiles: {rich_escape(selected_text)} "
                f"[dim](skipped: {rich_escape(skipped_text)})[/dim]"
            )
        else:
            console.print(f"Profiles: {rich_escape(selected_text)}")
    verb = "Replaced" if apply else "Would replace"
    console.print(f"{verb} [bold]{summary.occurrences}[/bold] occurrences.")
    warnings = sorted(set(summary.database_report.errors + summary.file_report.errors))
    if warnings:
        console.print(
            f"[yellow]Skipped {len(warnings)} unreadable/corrupt file"
            f"{'s' if len(warnings) != 1 else ''}:[/yellow]"
        )
        for warning in warnings[:20]:
            console.print(f"  [yellow]•[/yellow] {rich_escape(warning)}")
        if len(warnings) > 20:
            console.print(f"  … and {len(warnings) - 20} more")
    if not apply and summary.preflight_blockers:
        console.print(
            f"[red]Preflight blockers ({len(summary.preflight_blockers)} — "
            "these would prevent --apply):[/red]"
        )
        for blocker in summary.preflight_blockers:
            console.print(f"  [red]•[/red] {rich_escape(blocker)}")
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
    parser.add_argument(
        "--profile",
        action="append",
        dest="profiles",
        metavar="PROFILE",
        help=(
            "Only rewrite the given profile (ID or name from config.yaml); "
            "repeat or comma-separate for multiple (default: all profiles)"
        ),
    )
    parser.add_argument(
        "--exclude-profile",
        action="append",
        dest="exclude_profiles",
        metavar="PROFILE",
        help=(
            "Skip the given profile (ID or name from config.yaml); "
            "repeat or comma-separate for multiple"
        ),
    )
    parser.add_argument("--ignore-case", action="store_true", help="Match OLD terms case-insensitively")
    parser.add_argument(
        "--word-boundary",
        action="store_true",
        help="Require alphanumeric word boundaries on alphanumeric ends of OLD terms (e.g. 'age 19' skips 'page 19')",
    )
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
            word_boundary=args.word_boundary,
        )
        data_dir = args.data_dir.expanduser().resolve()
        rewrite_options = {
            "apply": args.apply,
            "cache_dir": args.cache_dir,
            "backup_dir": args.backup_dir,
            "console": console,
            "workers": args.workers,
            "profiles": args.profiles,
            "exclude_profiles": args.exclude_profiles,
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
        _print_summary(console, summary, apply=args.apply, plan=plan)
        return 0
    except Timeout:
        console.print("A prompt rewrite is already running for this install")
        return 1
    except (OSError, RewriteError, sqlite3.Error, ValueError, zlib.error) as exc:
        console.print("Rewrite failed:", str(exc), markup=False, highlight=False)
        return 1


if __name__ == "__main__":
    sys.exit(main())
