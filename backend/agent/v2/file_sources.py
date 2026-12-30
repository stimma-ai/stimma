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
(``source_tags``); ``stimma.ffmpeg`` and media programs a shell command runs
record theirs from the command (``source_ledger``); an SVG or HTML file is made
of the media inside it. Anything else (raw frames, an external encoder) is
declared with ``stimma.record_sources(out, inputs)`` or with ``sources=`` on
save, and a file nothing is known about says so when it is saved
(``unrecorded_note``).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy import select

from core.logging import get_logger
from database import MediaItem, MediaLineage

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


def note_bytes(workspace_dir: Path | str, digest: str | None, keys: Iterable[int | str]) -> None:
    """Content with this hash was made from these source keys (media ids or
    content hashes of files; see ``source_tags``), or, with no keys, from
    nothing. Synchronous: called from inside the save."""
    given = list(dict.fromkeys(keys))
    kept = [k for k in given if k != digest]
    if digest and (kept or not given):
        _write_ledger(workspace_dir, {digest: _entry(kept)})


def note_written(workspace_dir: Path | str, path: Path, keys: Iterable[int | str]) -> None:
    """``note_bytes`` for a file just written."""
    note_bytes(workspace_dir, file_digest(Path(path)), keys)


def note_download(workspace_dir: Path | str, path: Path) -> None:
    """A file came from the web: saved as is, it is an import."""
    digest = file_digest(Path(path))
    if digest:
        _write_ledger(workspace_dir, {digest: {"sources": [], "imported": True}})


def note_saved_as(workspace_dir: Path | str | None, digest: str | None, media_id: int, path: Path) -> None:
    """A file was saved as this library item, which may have other bytes (an
    SVG is cleaned as it is saved): what is made from the file is made from the
    item, and what is learned about the file later belongs to the item."""
    if workspace_dir is not None and digest:
        entry = read_ledger(workspace_dir)["files"].get(digest) or {"sources": []}
        # Files with the same bytes can be saved as different items.
        items = {**(entry.get("items") or {}), str(Path(path).resolve()): media_id}
        _write_ledger(workspace_dir, {digest: {**entry, "item": media_id, "items": items}})


_DOCUMENTS = {".svg", ".html", ".htm"}
_EMBEDDED = re.compile(r"data:(?:image|video|audio)/[\w.+-]+;base64,([A-Za-z0-9+/=\s]+)")
_SVG_REFERENCE = re.compile(r"""\bhref\s*=\s*["']([^"'#]+)["']""")


def embedded_keys(text: str) -> list[str]:
    """Content hashes of the media embedded in an SVG or HTML document."""
    keys = []
    for data in _EMBEDDED.findall(text):
        try:
            keys.append(hashlib.sha256(base64.b64decode(data)).hexdigest())
        except (binascii.Error, ValueError):
            continue
    return list(dict.fromkeys(keys))


def _document_key(workspace_dir: Path | str, path: Path) -> str | None:
    """The key of an SVG or HTML file, recorded as made of the media it embeds
    or shows on top of anything already known about it. One that shows files
    beside it is keyed by those too: the same page with another picture in
    photo.png is another page."""
    from flow_runtime.layout_bundle import extract_all_refs

    digest = file_digest(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return digest
    refs = [*extract_all_refs(text), *(_SVG_REFERENCE.findall(text) if path.suffix.lower() == ".svg" else [])]
    shown = [path.parent / ref for ref in dict.fromkeys(refs) if "://" not in ref and not ref.startswith("data:")]
    beside = [d for p in shown if p.suffix and (d := file_digest(p))]
    key = hashlib.sha256("\n".join([digest, *beside]).encode()).hexdigest() if digest and beside else digest
    files = read_ledger(workspace_dir)["files"]
    known = [k for d in dict.fromkeys((key, digest)) for k in (files.get(d) or {}).get("sources") or []]
    sources = list(dict.fromkeys([*known, *embedded_keys(text), *beside]))
    if key and sources != ((files.get(key) or {}).get("sources") or []):
        _write_ledger(workspace_dir, {key: _entry(sources)})
    return key


def source_key(workspace_dir: Path | str | None, path: Path) -> str | None:
    """The key of a file, or of a layout folder by its page."""
    path = Path(path)
    if path.is_dir():
        path = path / "index.html"
    if workspace_dir is not None and path.suffix.lower() in _DOCUMENTS:
        return _document_key(workspace_dir, path)
    return file_digest(path)


async def keys_of(workspace_dir: Path | str, item: Path | int) -> list[int | str]:
    """Source keys for something made from this library item or workspace file."""
    if isinstance(item, int):
        return [item]
    digest = await asyncio.to_thread(source_key, workspace_dir, item)
    return [digest] if digest else []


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
    be read (to show the item itself, not just name it as a source). Of several
    copies of the same bytes, one that says how it was made comes first."""
    if not digests:
        return {}
    query = select(MediaItem.file_hash, MediaItem.id, MediaItem.generation_metadata).where(
        MediaItem.file_hash.in_(list(set(digests))),
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
    )
    if available:
        query = query.where((MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None)))  # noqa: E712
    rows = await session.execute(query.order_by(MediaItem.id.desc()))
    found: dict[str, tuple[int, int]] = {}
    for file_hash, media_id, raw in rows.all():
        rank = _record_rank(raw)
        if file_hash not in found or rank > found[file_hash][0]:
            found[file_hash] = (rank, media_id)
    return {file_hash: media_id for file_hash, (_, media_id) in found.items()}


def _record_rank(raw: Any) -> int:
    """How much an item says about how it was made: 2 with a tool or inputs, 0
    for a file saved from code with nothing recorded, 1 otherwise."""
    from utils.lineage import decode_metadata

    meta = decode_metadata(raw)
    if meta.get("tool_id") or meta.get("source_inputs"):
        return 2
    return 0 if meta.get("task_type") == "code" else 1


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
        if _record_rank(meta) == 0:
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
    saved_as = {d: files[d]["item"] for d in reachable if d not in library and (files.get(d) or {}).get("item")}
    if saved_as:
        present = set((await session.execute(select(MediaItem.id).where(
            MediaItem.id.in_(list(set(saved_as.values()))),
            MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None)))).scalars())
        library.update({d: media_id for d, media_id in saved_as.items() if media_id in present})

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
    digests = await asyncio.to_thread(lambda: [source_key(workspace_dir, p) for p in paths])
    return await _resolve(session, workspace_dir, [d for d in digests if d])


async def _saved_file_sources(session, workspace_dir: Path | str | None, path: Path) -> tuple[list[int], int | None]:
    digest = await asyncio.to_thread(source_key, workspace_dir, path)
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


# Media a file can be "made from". Text, data and bundles are not.
SOURCED_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".avif", ".heic", ".gif", ".bmp", ".tif", ".tiff",
                     ".mp4", ".mov", ".webm", ".mkv", ".m4v", ".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac"}


async def unrecorded_note(session, workspace_dir: Path | str | None, path: Path, *,
                          drawings: bool = False) -> str | None:
    """What to tell the agent when it saves or shows a media file nothing is
    known about, or one made from such a file. None when there is nothing to
    say. An SVG is usually written from nothing: ``drawings`` when this one may
    not have been."""
    try:
        return await _unrecorded_note(session, workspace_dir, path, drawings=drawings)
    except Exception as e:  # A note, never a reason to fail the save or the call.
        log.warning(f"[file-sources] could not check what a file was made from: {e}")
        return None


async def _unrecorded_note(session, workspace_dir: Path | str | None, path: Path, *,
                           drawings: bool) -> str | None:
    path = Path(path)
    media = path.suffix.lower() in SOURCED_SUFFIXES or (drawings and path.suffix.lower() == ".svg")
    if workspace_dir is None or not media or not path.is_file():
        return None
    digest = await asyncio.to_thread(file_digest, path)
    files = read_ledger(workspace_dir)["files"]
    unknown, pending, seen = [], [digest], set()
    while pending:
        key = pending.pop()
        if not isinstance(key, str) or key in seen:
            continue
        seen.add(key)
        entry = files.get(key)
        if entry is None or entry.get("incomplete"):
            unknown.append(key)
        elif not entry.get("imported") and not entry.get("item"):
            pending.extend(entry.get("sources") or [])
    if not unknown or len(await library_ids_by_hash(session, unknown)) == len(unknown):
        return None
    root = Path(workspace_dir)
    name = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
    return (f"[sources] {name} has no full record of what it was made from. If it was made from library media, "
            f"call await stimma.record_sources({name!r}, [inputs]) in run_code; that also completes the saved item.")


async def complete_saved_items(session, workspace_dir: Path | str, path: Path) -> list[int]:
    """Add what is now known about this file to the library item agent code
    already saved from it, and to blank items with the same bytes. A tool's own
    results are never touched."""
    from utils.lineage import decode_metadata, propagate_tool_lineage, record_lineage_from_inputs

    digest = await asyncio.to_thread(file_digest, Path(path))
    key = await asyncio.to_thread(source_key, workspace_dir, path)
    entry = read_ledger(workspace_dir)["files"].get(key) or {}
    saved_as = (entry.get("items") or {}).get(str(Path(path).resolve()))
    rows = (await session.execute(select(MediaItem).where(
        (MediaItem.file_hash == digest) | (MediaItem.id == saved_as),
        MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None),
    ))).scalars().all()
    made_in_code = {None, "code", "imported", "vector", "agent_edit", "agent_compose", "video-stitch"}
    items = [(item, meta) for item in rows if (meta := decode_metadata(item.generation_metadata)).get("task_type") in made_in_code
             and str(meta.get("source") or "").startswith("agent_v2")
             and (item.id == saved_as or _record_rank(meta) < 2)]
    recorded, base = await _saved_file_sources(session, workspace_dir, path)
    own = {item.id for item, _ in items}
    completed = []
    for item, meta in items:
        before = _dedupe(entry.get("media_id") for entry in meta.get("source_inputs") or [] if isinstance(entry, dict))
        sources = _dedupe([*before, *(s for s in recorded if s not in own)])
        if sources == before:
            continue
        made = await build_edit_provenance(session, sources, output_format=item.file_format, base=base)
        if not made.get("source_inputs"):
            continue
        if meta.get("task_type") == "vector":
            made["task_type"] = "vector"
        item.generation_metadata = json.dumps({
            **meta, **{key: made.get(key) for key in ("task_type", "tool_id", "source_inputs", "lineage_trace")}})
        item.tool_id = made.get("tool_id")
        inspired = (await session.execute(select(MediaLineage.source_media_id, MediaLineage.task_type).where(
            MediaLineage.media_id == item.id, MediaLineage.relationship_type == "inspired",
        ).order_by(MediaLineage.source_order))).all()
        await record_lineage_from_inputs(session, item.id, made["source_inputs"], made["task_type"])
        for order, (source, task_type) in enumerate(inspired, start=len(made["source_inputs"])):
            session.add(MediaLineage(media_id=item.id, source_media_id=source, source_order=order,
                                     task_type=task_type, relationship_type="inspired"))
        await propagate_tool_lineage(session, item.id, sources, own_tool_id=made.get("tool_id"))
        completed.append(item)
    await session.commit()
    from utils.websocket import broadcast_media_updated
    for item in completed:
        await broadcast_media_updated(item, ["generation_metadata"], session)
    return [item.id for item in completed]


async def sources_for_drawing(session, workspace_dir: Path | str | None, path: Path,
                              authored: str | None = None) -> list[int]:
    """What an SVG just written is made from. ``authored`` is the key of the
    file it was cleaned up from, when there was one."""
    if workspace_dir is None:
        return []
    digest = await asyncio.to_thread(source_key, workspace_dir, path)
    files = read_ledger(workspace_dir)["files"]
    known = [k for d in (authored, digest) if d for k in (files.get(d) or {}).get("sources") or []]
    return await _resolve(session, workspace_dir, [k for k in dict.fromkeys(known) if k not in (authored, digest)])


async def trace_ffmpeg_result(workspace_dir: Path | str, trace: FfmpegTrace) -> None:
    """After a successful ffmpeg run: record what its outputs were made from."""
    def record() -> None:
        keys = [d for p in dict.fromkeys(trace.inputs) if (d := file_digest(p))]
        for path in trace.outputs():
            note_written(workspace_dir, path, keys)

    try:
        await asyncio.to_thread(record)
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
    if original is None and workspace_dir is not None:
        entry = read_ledger(workspace_dir)["files"].get(await asyncio.to_thread(file_digest, Path(path))) or {}
        original = {"task_type": "imported"} if entry.get("imported") else None
    sources = _dedupe([*([based_on] if based_on is not None else []), *(explicit or []), *recorded])
    if not sources:
        return original
    fmt = Path(path).suffix.lstrip(".").lower()
    base = await build_edit_provenance(session, sources, output_format=fmt,
                                       base=based_on if based_on is not None else recorded_base)
    base.setdefault("tool_id", None)
    return {**base, "parameters": {}, "seed": None}
