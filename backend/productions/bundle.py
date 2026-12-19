"""Storage for a video built from clips by a small program.

The rendered mp4 is an ordinary video MediaItem. Beside it sits one internal
``production.source`` sidecar holding the program, the hand edits saved into
that version and the slots with their takes. Every take is ordinary media kept
alive by an ownership edge from the rendered mp4, the same edge prints use for
their inputs, so deleting the video releases its takes and restoring an older
version carries both the sidecar and the edges (see ``SEAMS.md``).

The sidecar's ``info_json`` (what the revisions API returns) never carries the
program source.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import Asset, AssetRevision, MediaItem, UserPreference

PRODUCTION_SOURCE_FORMAT = "production.source"
PRODUCTION_SOURCE_VERSION = 1
DISPLAY_LABEL = "Video timeline"
TOOL_ID = "video_program"
TAKE_ROLE = "take"
DRAFT_KEY_PREFIX = "production_draft:"
TEXT_CACHE_SUBDIR = "video-text"
FRAMES_CACHE_SUBDIR = "video-frames"

_TAKE_ID_RE = re.compile(r"^t(\d+)$")


class ProductionSourceMissing(LookupError):
    """The media has no available video program."""


class ProductionMediaMissing(RuntimeError):
    """A take the timeline uses is no longer on disk."""


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------


def empty_edits() -> dict[str, Any]:
    return {"overrides": {}, "takes": {}, "params": {}}


def normalize_edits(edits: Any) -> dict[str, Any]:
    """``{"overrides", "takes", "params"}``, each a dict, whatever came in, plus ``order`` when given.

    ``order`` (the main track's order by hand) is a list of item ids; in a draft it may also be
    None, which takes back a saved order.
    """
    from productions.runner import valid_order

    out = empty_edits()
    if isinstance(edits, dict):
        for key in out:
            value = edits.get(key)
            if isinstance(value, dict):
                out[key] = copy.deepcopy(value)
        if "order" in edits and (edits["order"] is None or valid_order(edits["order"])):
            out["order"] = copy.deepcopy(edits["order"])
    return out


def has_edits(edits: Any) -> bool:
    clean = normalize_edits(edits)
    return "order" in clean or any(clean.values())


def drop_program_order(edits: dict[str, Any], timeline: dict[str, Any]) -> dict[str, Any]:
    """Forget a hand order that the program's own order already gives."""
    if "order" in edits and not (timeline.get("order") or {}).get("hand"):
        edits.pop("order")
    return edits


def merged_edits(saved: Any, draft: Any) -> dict[str, Any]:
    """Saved edits with the draft merged over them, through the core's merge."""
    from productions import runner

    return normalize_edits(runner.merge_edits(normalize_edits(saved), normalize_edits(draft) if draft else None))


# ---------------------------------------------------------------------------
# Timeline facts
# ---------------------------------------------------------------------------


def _timeline_items(timeline: dict[str, Any]):
    for track in timeline.get("tracks") or []:
        for item in (track or {}).get("items") or []:
            if isinstance(item, dict):
                yield item


def timeline_item_count(timeline: dict[str, Any]) -> int:
    return sum(1 for _ in _timeline_items(timeline))


def used_take_media(timeline: dict[str, Any]) -> list[tuple[str, int]]:
    """``(slot, media_id)`` for every take the timeline actually plays, in order, once each."""
    seen: set[int] = set()
    out: list[tuple[str, int]] = []
    for item in _timeline_items(timeline):
        mid = item.get("media_id")
        if isinstance(mid, int) and not isinstance(mid, bool) and mid not in seen:
            seen.add(mid)
            out.append((str(item.get("slot") or ""), mid))
    return out


def pinned_media_by_slot(slots: dict[str, Any]) -> dict[str, list[int]]:
    return {
        name: [int(t["media_id"]) for t in (slot.get("takes") or []) if isinstance(t.get("media_id"), int)]
        for name, slot in (slots or {}).items()
    }


def take_media_ids(slots: dict[str, Any]) -> list[int]:
    ids: list[int] = []
    for mids in pinned_media_by_slot(slots).values():
        for mid in mids:
            if mid not in ids:
                ids.append(mid)
    return ids


# ---------------------------------------------------------------------------
# The stored bundle
# ---------------------------------------------------------------------------


def build_production_bundle(
    *,
    program_source: str,
    filename: str,
    meta: dict[str, Any],
    edits: dict[str, Any] | None,
    slots: dict[str, Any],
    timeline: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(bundle, summary_info)``; the summary never includes the program source."""
    clean_meta = {k: meta.get(k) for k in ("width", "height", "fps") if meta.get(k) is not None}
    bundle = {
        "version": PRODUCTION_SOURCE_VERSION,
        "filename": filename,
        "program_source": program_source,
        "meta": clean_meta,
        "edits": normalize_edits(edits),
        "slots": copy.deepcopy(slots or {}),
    }
    summary = {
        "format": PRODUCTION_SOURCE_FORMAT,
        "format_version": PRODUCTION_SOURCE_VERSION,
        "mime_type": "application/json",
        "display_label": DISPLAY_LABEL,
        "duration": timeline.get("duration"),
        "width": timeline.get("width", clean_meta.get("width")),
        "height": timeline.get("height", clean_meta.get("height")),
        "fps": timeline.get("fps", clean_meta.get("fps")),
        "item_count": timeline_item_count(timeline),
        "pinned_media": pinned_media_by_slot(slots),
        "descriptor": {"format": PRODUCTION_SOURCE_FORMAT},
    }
    return bundle, summary


async def attach_production_source(
    session: AsyncSession,
    *,
    media: MediaItem,
    profile_id: str,
    program_source: str,
    filename: str,
    meta: dict[str, Any],
    edits: dict[str, Any] | None,
    slots: dict[str, Any],
    timeline: dict[str, Any],
) -> dict[str, Any]:
    """Attach the sidecar to the rendered media and pin every take. Returns the bundle."""
    from asset_service import acquire_media_owner
    from media_sidecars import attach_sidecars, companions_for_media
    from providers.base import OutputSidecar
    from scalable_image_bundle import SCALABLE_OWNER_ROOT_KIND

    bundle, summary = build_production_bundle(
        program_source=program_source, filename=filename, meta=meta,
        edits=edits, slots=slots, timeline=timeline,
    )
    data = json.dumps(bundle, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    summary.update(sha256=digest, byte_size=len(data))
    await attach_sidecars(
        session, media=media, sidecars=[OutputSidecar(info=summary, data=data)],
        profile_id=profile_id, allow_internal_scalable=True,
    )
    persisted = await companions_for_media(session, media.id, profile_id, include_paths=True)
    if not any(
        c.get("format") == PRODUCTION_SOURCE_FORMAT and c.get("status") == "available"
        and c.get("sha256") == digest and c.get("file") and Path(c["file"]).is_file()
        for c in persisted
    ):
        raise RuntimeError("Failed to store the video's program.")

    for take_id in take_media_ids(slots):
        if take_id == media.id:
            continue
        await acquire_media_owner(
            session,
            media_id=take_id,
            root_kind=SCALABLE_OWNER_ROOT_KIND,
            root_id=str(media.id),
            role=TAKE_ROLE,
            idempotency_key=f"production-take:{media.id}:{take_id}",
            allow_deleted=True,
        )
    return bundle


async def production_summary(session: AsyncSession, media_id: int, profile_id: str) -> dict[str, Any] | None:
    """The sidecar's safe summary, or None when the media has no video program."""
    from media_sidecars import companions_for_media

    companions = await companions_for_media(session, media_id, profile_id, include_paths=False)
    return next(
        (c for c in companions if c.get("format") == PRODUCTION_SOURCE_FORMAT and c.get("status") == "available"),
        None,
    )


async def load_production_source(session: AsyncSession, media_id: int, profile_id: str) -> dict[str, Any]:
    """The stored bundle of ``media_id``; raises ``ProductionSourceMissing`` when it has none."""
    from media_sidecars import companions_for_media

    companions = await companions_for_media(session, media_id, profile_id, include_paths=True)
    record = next(
        (c for c in companions if c.get("format") == PRODUCTION_SOURCE_FORMAT and c.get("status") == "available"),
        None,
    )
    if record is None or not record.get("file") or not Path(record["file"]).is_file():
        raise ProductionSourceMissing(f"Media {media_id} is not a video made from clips with a program.")
    raw = await asyncio.to_thread(Path(record["file"]).read_text, encoding="utf-8")
    bundle = json.loads(raw)
    bundle["edits"] = normalize_edits(bundle.get("edits"))
    bundle.setdefault("slots", {})
    bundle.setdefault("meta", {})
    return bundle


async def resolve_media_paths(session: AsyncSession, media_ids: list[int]) -> dict[int, Path]:
    """Files on disk for ``media_ids``; raises ``ProductionMediaMissing`` naming the ones that are gone."""
    ids = sorted({int(m) for m in media_ids})
    if not ids:
        return {}
    rows = (await session.execute(
        select(MediaItem.id, MediaItem.file_path).where(MediaItem.id.in_(ids))
    )).all()
    paths = {int(mid): Path(fp) for mid, fp in rows if fp and Path(fp).is_file()}
    missing = [mid for mid in ids if mid not in paths]
    if missing:
        raise ProductionMediaMissing(f"Clips no longer available: media {', '.join(map(str, missing))}")
    return paths


async def current_media_id(session: AsyncSession, asset_id: int) -> int:
    """The primary media of an asset's current version."""
    asset = await session.get(Asset, int(asset_id))
    if asset is None or asset.deleted_at is not None or asset.current_revision_id is None:
        raise ValueError(f"Asset {asset_id} not found")
    revision = await session.get(AssetRevision, asset.current_revision_id)
    if revision is None or revision.primary_media_id is None:
        raise ValueError(f"Asset {asset_id} has no current version")
    return int(revision.primary_media_id)


async def asset_id_for_media(session: AsyncSession, media_id: int) -> int | None:
    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == int(media_id), AssetRevision.deleted_at.is_(None),
        )
    )
    return int(revision.asset_id) if revision is not None else None


# ---------------------------------------------------------------------------
# Takes
# ---------------------------------------------------------------------------


def _take_number(take_id: Any) -> int:
    m = _TAKE_ID_RE.match(str(take_id or ""))
    return int(m.group(1)) if m else 0


def next_take_number(takes: list[dict[str, Any]]) -> int:
    return max((_take_number(t.get("id")) for t in takes), default=0) + 1


async def take_record(media: MediaItem, *, take_id: str, label: str | None, marks: Any) -> dict[str, Any]:
    """A stored take for ``media``, probing its file for length, size, rate and sound."""
    from productions import probe

    path = Path(media.file_path)
    try:
        facts = await probe.probe_media(path)
    except Exception as exc:
        raise ValueError(f"Media {media.id} could not be read as a clip, still or sound: {exc}") from exc
    clean_marks: dict[str, float] = {}
    if isinstance(marks, dict):
        for name, value in marks.items():
            if isinstance(name, str) and isinstance(value, (int, float)) and not isinstance(value, bool):
                clean_marks[name] = float(value)
    return {
        "id": take_id,
        "kind": facts.get("kind"),
        "media_id": int(media.id),
        "media_hash": media.file_hash,
        "label": label or f"Take {_take_number(take_id)}",
        "duration": facts.get("duration"),
        "width": facts.get("width"),
        "height": facts.get("height"),
        "fps": facts.get("fps"),
        "has_audio": bool(facts.get("has_audio")),
        "marks": clean_marks,
    }


async def add_takes(
    slot: dict[str, Any] | None,
    new_takes: list[tuple[MediaItem, str | None, Any]],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """The slot with ``new_takes`` (``(media, label, marks)``) appended, or replacing its takes.

    Take ids are ``t1``, ``t2``, ... and never reused within a slot: appending
    keeps every old id, replacing continues the numbering. A media already in
    the slot keeps its take (a new label or marks update it).
    """
    slot = copy.deepcopy(slot) if isinstance(slot, dict) else {}
    old = list(slot.get("takes") or [])
    number = next_take_number(old)
    takes = [] if replace else old
    for media, label, marks in new_takes:
        existing = next((t for t in takes if t.get("media_id") == media.id), None)
        if existing is not None:
            if label:
                existing["label"] = label
            if isinstance(marks, dict) and marks:
                existing["marks"] = {k: float(v) for k, v in marks.items()
                                     if isinstance(v, (int, float)) and not isinstance(v, bool)}
            continue
        if replace:
            kept = next((t for t in old if t.get("media_id") == media.id), None)
            if kept is not None:
                takes.append(kept)
                continue
        takes.append(await take_record(media, take_id=f"t{number}", label=label, marks=marks))
        number += 1
    slot["takes"] = takes
    kinds = [t.get("kind") for t in takes if t.get("kind")]
    slot["kind"] = kinds[0] if kinds else slot.get("kind") or "clip"
    return slot


def take_ids(slots: dict[str, Any], slot: str) -> list[str]:
    return [str(t.get("id")) for t in ((slots.get(slot) or {}).get("takes") or [])]


def drop_stale_take_choices(edits: dict[str, Any], slots: dict[str, Any]) -> dict[str, Any]:
    """Forget a chosen take that is no longer in its slot."""
    takes = edits.get("takes") or {}
    for name in list(takes):
        if name in slots and str(takes[name]) not in take_ids(slots, name):
            takes.pop(name)
    return edits


# ---------------------------------------------------------------------------
# Drafts of hand edits: one user_preferences row per asset
# ---------------------------------------------------------------------------


def draft_key(asset_id: int) -> str:
    return f"{DRAFT_KEY_PREFIX}{int(asset_id)}"


async def get_draft(session: AsyncSession, asset_id: int) -> dict[str, Any] | None:
    row = await session.get(UserPreference, draft_key(asset_id))
    if row is None:
        return None
    try:
        value = json.loads(row.value)
    except (TypeError, ValueError):
        return None
    return normalize_edits(value.get("edits")) if isinstance(value, dict) else None


def _prune_flat(saved: Any, draft: Any) -> dict[str, Any]:
    saved = saved if isinstance(saved, dict) else {}
    return {k: v for k, v in (draft or {}).items() if (k in saved if v is None else saved.get(k) != v)}


def prune_draft(saved: Any, draft: Any) -> dict[str, Any]:
    """The draft without what the saved edits already say.

    Saving a new version folds the draft into that version's saved edits but leaves the draft
    row alone, so a hand edit is never lost between the save and the version being shown. Once
    the version is current, its saved edits make those draft entries redundant; this drops them.
    """
    saved, draft = normalize_edits(saved), normalize_edits(draft)
    overrides: dict[str, Any] = {}
    for item_id, ov in draft["overrides"].items():
        kept = _prune_flat(saved["overrides"].get(item_id), ov) if isinstance(ov, dict) else {}
        if kept:
            overrides[item_id] = kept
    out = {"overrides": overrides, "takes": _prune_flat(saved["takes"], draft["takes"]),
           "params": _prune_flat(saved["params"], draft["params"])}
    if "order" in draft and draft["order"] != saved.get("order"):
        out["order"] = draft["order"]
    return out


async def put_draft(session: AsyncSession, asset_id: int, edits: Any) -> dict[str, Any]:
    clean = normalize_edits(edits)
    value = json.dumps({"edits": clean})
    row = await session.get(UserPreference, draft_key(asset_id))
    if row is None:
        session.add(UserPreference(key=draft_key(asset_id), value=value, updated_at=datetime.utcnow()))
    else:
        row.value = value
        row.updated_at = datetime.utcnow()
    await session.flush()
    return clean


async def delete_draft(session: AsyncSession, asset_id: int) -> bool:
    row = await session.get(UserPreference, draft_key(asset_id))
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True


# ---------------------------------------------------------------------------
# Text pictures
# ---------------------------------------------------------------------------


def text_cache_dir() -> Path:
    """Where the server keeps rendered text pictures (under the app's cache dir)."""
    import app_dirs

    path = Path(app_dirs.get_cache_dir()) / TEXT_CACHE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def frames_cache_dir() -> Path:
    """Where the server keeps strips of clip frames (under the app's cache dir)."""
    import app_dirs

    path = Path(app_dirs.get_cache_dir()) / FRAMES_CACHE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


async def fill_text_images(timeline: dict[str, Any]) -> None:
    from productions import text

    await asyncio.to_thread(text.ensure_text_images, timeline, text_cache_dir())


def safe_program_name(filename: str | None) -> str:
    base = Path(str(filename or "video.py").replace("\\", "/")).name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-") or "video"
    return f"{stem}.py"

