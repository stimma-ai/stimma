"""Which library media a workspace file was made from, recorded as the file is written.

The agent makes media in code (Pillow, NumPy, ``stimma.ffmpeg``,
``stimma.join_video``) and then shows or saves the result. Here the platform
notes, per output file, the library media that went into that file, so the save
inherits exactly those. Nothing is guessed from what else the run touched.

Records are keyed by the file's content hash, not its path: a copy or rename
keeps its sources, an overwrite drops them. An input resolves to library media
when its bytes are a library item (a workspace copy, a tool result), else to the
sources recorded for those bytes, so chains flatten: a file made from a file made
from library clips lists the clips. The ledger lives in the chat workspace.

Images saved from Pillow record the sources their data carried
(``source_tags``); ffmpeg runs, through ``stimma.ffmpeg`` or a shell command,
record theirs from the command (``source_ledger``). Anything else
(raw frames, an external encoder) is declared with
``stimma.record_sources(out, inputs)`` or with ``sources=`` on save.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy import select

from core.logging import get_logger
from database import MediaItem

from .source_ledger import FfmpegTrace, ffmpeg_inputs, file_digest, read_ledger, write_ledger  # noqa: F401

log = get_logger(__name__)

_VIDEO_FORMATS = {"mp4", "mov", "webm", "mkv", "avi", "m4v", "gif"}
_AUDIO_FORMATS = {"mp3", "wav", "flac", "aac", "m4a", "ogg", "opus"}

def _dedupe(ids: Iterable[Any]) -> list[int]:
    return list(dict.fromkeys(int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)))


def _write_ledger(workspace_dir: Path | str, entries: dict[str, dict[str, Any]]) -> None:
    try:
        write_ledger(workspace_dir, entries)
    except OSError as e:
        log.warning(f"[file-sources] could not record sources: {e}")


def _entry(sources: Iterable[Any], base: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"sources": list(sources)}
    if base is not None:
        entry["base"] = base
    return entry


def note_written(workspace_dir: Path | str, path: Path, keys: Iterable[int | str]) -> None:
    """A file was just written from data carrying these source keys (media ids
    or content hashes of files; see ``source_tags``). Synchronous: called from
    inside the save."""
    digest = file_digest(Path(path))
    keys = [k for k in dict.fromkeys(keys) if k != digest]
    if digest and keys:
        _write_ledger(workspace_dir, {digest: _entry(keys)})


async def record_sources(workspace_dir: Path | str | None, outputs: Sequence[Path], sources: Sequence[int],
                         base: int | None = None) -> None:
    """Note that each output file was made from ``sources`` (library media ids).
    ``base`` names the one it is a changed version of, when there are several."""
    sources = _dedupe(sources)
    if workspace_dir is None or not outputs or not sources:
        return
    digests = [d for d in await asyncio.to_thread(lambda: [file_digest(Path(p)) for p in outputs]) if d]
    if digests:
        _write_ledger(workspace_dir, {d: _entry(sources, base if base in sources else None) for d in digests})


async def library_ids_by_hash(session, digests: Sequence[str], *, available: bool = False) -> dict[str, int]:
    """Library items by content hash. ``available``: only ones whose file can
    be read (to show the item itself, not just name it as a source)."""
    if not digests:
        return {}
    query = select(MediaItem.file_hash, MediaItem.id).where(
        MediaItem.file_hash.in_(list(set(digests))),
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
    )
    if available:
        query = query.where((MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None)))  # noqa: E712
    rows = await session.execute(query.order_by(MediaItem.id.desc()))
    found: dict[str, int] = {}
    for file_hash, media_id in rows.all():
        found.setdefault(file_hash, media_id)
    return found


async def library_item_for_file(session, path: Path, project_id: int | None = None) -> int | None:
    """The library item a workspace file is a copy of, whatever its name: code
    copies tool results to paths of its own. Showing such a file shows that
    item, with its history, and never makes a second one."""
    digest = await asyncio.to_thread(file_digest, Path(path))
    if not digest:
        return None
    existing = (await library_ids_by_hash(session, [digest], available=True)).get(digest)
    if existing is not None and project_id is not None:
        from project_service import attach_media_to_project
        await attach_media_to_project(session, project_id, existing)
        # As a save would: a card is written through another session.
        await session.commit()
    return existing


async def _original_record(session, path: Path) -> dict[str, Any] | None:
    """How the library item this file is a copy of was made, for a save that
    makes a new item of it: the copy says what the original says. An item with
    no record of its own is an import. None when the library has no such item."""
    from utils.lineage import decode_metadata

    digest = await asyncio.to_thread(file_digest, Path(path))
    if not digest:
        return None
    rows = await session.execute(select(MediaItem.generation_metadata).where(
        MediaItem.file_hash == digest,
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
    ).order_by(MediaItem.id))
    imported = None
    for raw in rows.scalars():
        meta = decode_metadata(raw)
        task_type = meta.get("task_type")
        if task_type == "code" and not meta.get("tool_id") and not meta.get("source_inputs"):
            continue  # Written in code with nothing recorded.
        if not task_type or task_type == "imported":
            imported = {"task_type": "imported"}
            continue
        return {
            **{key: meta.get(key) for key in (
                "tool_id", "generator", "model", "prompt", "negative_prompt", "prompt_metadata", "seed")},
            "task_type": task_type,
            "parameters": meta.get("parameters") if isinstance(meta.get("parameters"), dict) else {},
            "source_inputs": meta.get("source_inputs") or [],
            "lineage_trace": meta.get("lineage_trace") or [],
        }
    return imported


async def _resolve(session, workspace_dir: Path | str | None, keys: Sequence[Any]) -> list[int]:
    """Source keys as library media ids, in order. A media id is itself; a
    content hash is the library item with those bytes, else the sources recorded
    for those bytes, so chains flatten to library media."""
    files = read_ledger(workspace_dir)["files"] if workspace_dir is not None else {}

    def recorded(digest: str) -> list[Any]:
        return list((files.get(digest) or {}).get("sources") or [])

    # Every hash reachable through the ledger, for one library lookup.
    reachable: dict[str, None] = {}
    pending = [k for k in keys if isinstance(k, str)]
    while pending:
        digest = pending.pop()
        if digest not in reachable:
            reachable[digest] = None
            pending.extend(k for k in recorded(digest) if isinstance(k, str))
    library = await library_ids_by_hash(session, list(reachable))

    out: list[int] = []

    def expand(key: Any, seen: frozenset[str]) -> None:
        if isinstance(key, int) and not isinstance(key, bool):
            out.append(key)
        elif isinstance(key, str):
            if key in library:
                out.append(library[key])
            elif key not in seen:
                for inner in recorded(key):
                    expand(inner, seen | {key})

    for key in keys:
        expand(key, frozenset())
    return list(dict.fromkeys(out))


async def sources_for_files(session, workspace_dir: Path | str | None, paths: Sequence[Path]) -> list[int]:
    """Library media behind these files, in input order (see module docstring)."""
    digests = await asyncio.to_thread(lambda: [file_digest(Path(p)) for p in paths])
    return await _resolve(session, workspace_dir, [d for d in digests if d])


async def _saved_file_sources(session, workspace_dir: Path | str | None, path: Path) -> tuple[list[int], int | None]:
    digest = await asyncio.to_thread(file_digest, Path(path))
    if workspace_dir is None or not digest:
        return [], None
    entry = read_ledger(workspace_dir)["files"].get(digest) or {}
    sources = await _resolve(session, workspace_dir, entry.get("sources") or [])
    base = entry.get("base")
    return sources, base if base in sources else None


async def sources_for_file(session, workspace_dir: Path | str | None, path: Path) -> list[int]:
    """Recorded sources of a file about to be saved. A file that is itself a
    library item has none of its own: saving it again is not a derivation."""
    return (await _saved_file_sources(session, workspace_dir, path))[0]


async def trace_ffmpeg_result(session, workspace_dir: Path | str | None, trace: FfmpegTrace) -> None:
    """After a successful ffmpeg run: record its outputs' library sources."""
    try:
        outputs = await asyncio.to_thread(trace.outputs)
        if not outputs or not trace.inputs:
            return
        # ffmpeg calls run in gather(); the lookup owns its read transaction so
        # concurrent calls never share (and invalidate) the chat's session.
        from sqlalchemy.ext.asyncio import async_sessionmaker
        async with async_sessionmaker(session.bind, expire_on_commit=False)() as own:
            sources = await sources_for_files(own, workspace_dir, trace.inputs)
        await record_sources(workspace_dir, outputs, sources)
    except Exception as e:  # Lineage is a record, never a reason to fail the call.
        log.warning(f"[file-sources] ffmpeg trace failed: {e}")


# --- provenance for a saved file ---------------------------------------------

def _kind(fmt: str | None) -> str:
    fmt = (fmt or "").lower()
    if fmt in _VIDEO_FORMATS:
        return "video"
    if fmt in _AUDIO_FORMATS:
        return "audio"
    return "image"


async def build_edit_provenance(session, source_media_ids: list[int], *, output_format: str | None = None,
                                base: int | None = None) -> dict[str, Any]:
    """Provenance for a file made in agent code from library media.

    Made from one thing, it is an edit of it: the source's own history carries
    on as ``lineage_trace`` and reads as one line. Made from several, it is a
    new thing with those as its inputs (a video of two or more videos is a
    stitch of its clips): each input keeps its own history, none of it is this
    file's. ``base`` names the one input a several-source file is a changed
    version of, which makes it an edit of that one with the rest as inputs.
    """
    source_media_ids = list(dict.fromkeys(source_media_ids))
    provenance: dict[str, Any] = {"task_type": "agent_edit", "source_media_ids": source_media_ids}
    if not source_media_ids:
        return provenance
    result = await session.execute(select(MediaItem).where(MediaItem.id.in_(source_media_ids)))
    source_items = {item.id: item for item in result.scalars().all()}
    if not source_items:
        return provenance

    if len(source_media_ids) == 1:
        base = source_media_ids[0]
    elif base not in source_media_ids:
        base = None
    if base is not None and base != source_media_ids[0]:
        source_media_ids = [base, *(mid for mid in source_media_ids if mid != base)]
        provenance["source_media_ids"] = source_media_ids

    video_sources = [mid for mid in source_media_ids if mid in source_items and _kind(source_items[mid].file_format) == "video"]
    stitched = base is None and _kind(output_format) == "video" and len(video_sources) >= 2
    if stitched:
        provenance["task_type"] = "video-stitch"
    elif base is None:
        provenance["task_type"] = "agent_compose"

    lineage_trace: list[dict] = []
    base_item = source_items.get(base) if base is not None else None
    if base_item is not None:
        from utils.lineage import build_inherited_lineage_trace, decode_metadata
        base_gen = decode_metadata(base_item.generation_metadata)
        lineage_trace = build_inherited_lineage_trace(base_item)
        # An edit carries its source's tool, for tool lineage propagation.
        if base_gen.get("tool_id"):
            provenance["tool_id"] = base_gen["tool_id"]
    provenance["lineage_trace"] = lineage_trace

    def role(mid: int) -> str:
        kind = _kind(source_items[mid].file_format)
        if kind == "video":
            return "clip" if stitched else "input_video"
        if kind == "audio":
            return "input_audio"
        return "source_image" if mid == base else "image"

    provenance["source_inputs"] = [
        {"media_id": mid, "role": role(mid), "file_path": source_items[mid].file_path}
        for mid in source_media_ids if mid in source_items
    ]
    return provenance


async def provenance_for_saved_file(session, workspace_dir: Path | str | None, path: Path,
                                    explicit: Sequence[int] | None = None,
                                    based_on: int | None = None) -> dict[str, Any] | None:
    """Provenance for ``library save`` of a workspace file: recorded sources plus
    any the caller declared (declared first). None when there are none. An
    untouched copy of a library item keeps that item's own record."""
    original = await _original_record(session, path) if not explicit and based_on is None else None
    if original is not None and original["task_type"] != "imported":
        return original
    recorded, recorded_base = await _saved_file_sources(session, workspace_dir, path)
    sources = _dedupe([*([based_on] if based_on is not None else []), *(explicit or []), *recorded])
    if not sources:
        return original
    fmt = Path(path).suffix.lstrip(".").lower()
    base = await build_edit_provenance(session, sources, output_format=fmt,
                                       base=based_on if based_on is not None else recorded_base)
    base.setdefault("tool_id", None)
    return {**base, "parameters": {}, "seed": None}
