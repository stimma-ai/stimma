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
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger
from database import Asset, AssetRevision, MediaItem, UserPreference

log = get_logger(__name__)

PRODUCTION_SOURCE_FORMAT = "production.source"
PRODUCTION_SOURCE_VERSION = 1
DISPLAY_LABEL = "Video timeline"
TOOL_ID = "video_program"
TAKE_ROLE = "take"
DRAFT_KEY_PREFIX = "production_draft:"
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


# What the person added by hand: ``added`` holds the items (a shot, words, a sound) by id, ``clips``
# the media put into a slot by hand, by slot. Present only when there is any; None takes one back.
HAND_ADDED = ("added", "clips")
ADDED_KINDS = ("shot", "card", "layer", "text", "audio", "graphic", "template", "captions")


def _valid_added(key: str, value: Any) -> bool:
    if key == "added":
        return isinstance(value, dict) and value.get("kind") in ADDED_KINDS
    return isinstance(value, list) and all(isinstance(m, int) and not isinstance(m, bool) for m in value)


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
        for key in HAND_ADDED:
            if isinstance(edits.get(key), dict) and edits[key]:
                out[key] = {str(k): copy.deepcopy(v) for k, v in edits[key].items() if v is None or _valid_added(key, v)}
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
        # The rules this timeline was laid out under: it is laid out the same way ever after.
        "rules": timeline.get("rules"),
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
    data = json.dumps(bundle).encode("utf-8")  # in the order things were added: it decides their place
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


# ---------------------------------------------------------------------------
# A plain clip as a video of one shot
# ---------------------------------------------------------------------------

CLIP_SHOT = "clip"


def clip_frame(take: dict[str, Any]) -> dict[str, Any]:
    """The size and rate of a video made around ``take``, on the even numbers an mp4 needs."""
    longest = max(int(take["width"]), int(take["height"]))
    scale = min(1.0, 3840 / longest)
    width, height = (max(16, 2 * round(int(v) * scale / 2 - 0.25)) for v in (take["width"], take["height"]))
    return {"width": width, "height": height, "fps": min(max(float(take.get("fps") or 24), 1.0), 120.0)}


def program_head(meta: dict[str, Any]) -> str:
    return (f'@production(width={meta["width"]}, height={meta["height"]}, fps={meta["fps"]:g}, background="#000000")\n'
            "def build(p):\n")


async def clip_bundle(media: MediaItem | None, session: AsyncSession | None = None) -> dict[str, Any]:
    """The program a plain clip stands for: one shot playing all of it.

    Nothing is stored until a version is saved from it, so any video can be opened in the editor
    or changed by the agent like one that was built from clips.
    """
    from productions import probe
    from utils.query_builder import VIDEO_FORMATS

    missing = ProductionSourceMissing(f"Media {getattr(media, 'id', None)} is not a video.")
    if (media is None or media.deleted_at is not None or not media.file_path
            or str(media.file_format or "").lower() not in VIDEO_FORMATS or not Path(media.file_path).is_file()):
        raise missing
    try:
        take = await take_record(media, take_id="t1", label=None, marks=None, session=session)
    except (ValueError, probe.ProbeError):
        raise missing from None
    if take["kind"] != "clip" or not take["duration"] or not take["width"] or not take["height"]:
        raise missing
    meta = clip_frame(take)
    return {
        "version": PRODUCTION_SOURCE_VERSION,
        "filename": "video.py",
        "program_source": program_head(meta) + f'    p.shot("{CLIP_SHOT}", "{CLIP_SHOT}")\n',
        "meta": meta,
        "edits": empty_edits(),
        "slots": {CLIP_SHOT: {"kind": "clip", "takes": [take]}},
        "plain_clip": True,
    }


async def load_production_source(session: AsyncSession, media_id: int, profile_id: str) -> dict[str, Any]:
    """The stored bundle of ``media_id``, or the one-shot program a plain clip stands for.

    Raises ``ProductionSourceMissing`` when it is not a video at all.
    """
    from media_sidecars import companions_for_media

    companions = await companions_for_media(session, media_id, profile_id, include_paths=True)
    record = next(
        (c for c in companions if c.get("format") == PRODUCTION_SOURCE_FORMAT and c.get("status") == "available"),
        None,
    )
    if record is None or not record.get("file") or not Path(record["file"]).is_file():
        if record is not None:
            raise ProductionSourceMissing(f"The program of media {media_id} is no longer on disk.")
        return await clip_bundle(await session.get(MediaItem, media_id), session)
    raw = await asyncio.to_thread(Path(record["file"]).read_text, encoding="utf-8")
    bundle = json.loads(raw)
    bundle["edits"] = normalize_edits(bundle.get("edits"))
    bundle.setdefault("slots", {})
    bundle["rules"] = bundle.get("rules") or 1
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


def given_title(media: MediaItem | None) -> str | None:
    """The name a video was saved under, for when it is shown without one."""
    if media is None or media.tool_id != TOOL_ID:
        return None
    try:
        found = json.loads(media.generation_metadata or "{}")
        title = (found.get("parameters") or {}).get("title")
    except (AttributeError, TypeError, ValueError):
        return None
    if isinstance(title, dict):
        title = title.get("value")
    return title.strip()[:200] or None if isinstance(title, str) else None


def _take_number(take_id: Any) -> int:
    m = _TAKE_ID_RE.match(str(take_id or ""))
    return int(m.group(1)) if m else 0


def next_take_number(takes: list[dict[str, Any]]) -> int:
    return max((_take_number(t.get("id")) for t in takes), default=0) + 1


async def faces_center(session: AsyncSession | None, media_id: int) -> list[float] | None:
    """Where the people in a clip or picture are, as fractions of it: the middle of the faces found, large ones first."""
    if session is None:
        return None
    from sqlalchemy import select

    from database import Face

    rows = (await session.execute(select(
        Face.bbox_x, Face.bbox_y, Face.bbox_width, Face.bbox_height, Face.confidence).where(Face.media_id == media_id))).all()
    sized = [(x + w / 2, y + h / 2, w * h) for x, y, w, h, sure in rows if (sure or 0) >= 0.6 and w * h >= 0.002]
    if not sized:
        return None
    # Somebody small in the background does not pull the picture off the person it is about.
    largest = max(a for _, _, a in sized)
    near = [f for f in sized if f[2] >= largest * 0.35]
    total = sum(a for _, _, a in near)
    return [round(min(1.0, max(0.0, sum(f[i] * f[2] for f in near) / total)), 4) for i in (0, 1)]


def spoken_words(media: MediaItem) -> str | None:
    """What a voice made from words says; None for any other media."""
    try:
        made = json.loads(media.generation_metadata or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(made, dict) or made.get("task_type") != "text-to-speech" or not isinstance(made.get("prompt"), str):
        return None
    # Directions to the voice stand in brackets; they are not said.
    return " ".join(re.sub(r"\[[^\]]*\]", " ", made["prompt"]).split())[:300] or None


def is_effect(media: MediaItem) -> bool:
    """Whether a sound was made as music or an effect: nobody speaks in it."""
    try:
        made = json.loads(media.generation_metadata or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(made, dict) and made.get("task_type") in ("text-to-audio", "text-to-music")


# A voice just made is listened to on the spot, for captions that fall on its words. That takes about a second,
# unless the models are still on their way: all the voices of one save together are waited for this long.
LISTEN_SECONDS = 15.0


class Patience:
    """How long one save still waits for words."""

    def __init__(self) -> None:
        self.left = LISTEN_SECONDS


async def words_heard(session: AsyncSession | None, media_id: int, *, patience: Patience | None = None) -> list[list[Any]]:
    """[word, start, end] for each word heard in a sound, in its seconds; empty when that is not known."""
    return await _words_of(session, media_id, patience=patience) or []


async def _words_of(session: AsyncSession | None, media_id: int, *, patience: Patience | None = None) -> list[list[Any]] | None:
    """The same, and None while nobody has listened to it.

    With ``patience``, a sound nobody has listened to yet is listened to now, for as long as there is some left."""
    if session is None:
        return None
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from speech.store import speech_now, stored_speech

    try:
        speech = await stored_speech(session, media_id)
        if speech is None and patience is not None and patience.left > 0:
            since = time.monotonic()
            try:
                speech = await speech_now(async_sessionmaker(session.bind, expire_on_commit=False), media_id, timeout=patience.left)
            finally:
                patience.left -= time.monotonic() - since
    except Exception as exc:  # the words are an extra: the video is made without
        log.warning("The words of a sound are not known", media_id=media_id, error=str(exc) or type(exc).__name__)
        return None
    if speech is None:
        return None
    # Without one sure time (a language that is not known), they are not on the sound at all.
    if not any(w.time_sure for w in speech.words):
        return []
    return [[w.text, round(w.start, 3), round(w.end, 3)] for w in speech.words]


async def listened(session: AsyncSession, media_ids: list[int]) -> bool:
    """Listens to voices whose words a video asks for, for as long as a save waits; whether any are known now."""
    patience = Patience()
    return any([await words_heard(session, int(i), patience=patience) for i in media_ids])


async def with_words(session: AsyncSession, slots: dict[str, Any]) -> dict[str, Any]:
    """The slots with the words of recorded voices, clips with sound too, that were not known when they came in,
    and are by now.

    Nothing could follow those words so far, so nothing changes. A voice made from words has had them
    spread over its speech, and what the program made of that keeps it: when they are heard is told apart
    (``heard_since``). ``quiet`` says that somebody listened and heard no words."""
    async def heard(take: dict[str, Any]) -> dict[str, Any]:
        take = {k: v for k, v in take.items() if k != "quiet"}
        if not (take.get("kind") == "audio" or take.get("has_audio")) or any(take.get(k) for k in ("words", "heard_since", "effect")):
            return take
        words = await _words_of(session, int(take["media_id"]))
        if take.get("said"):
            return {**take, "heard_since": words} if words else take
        return take if words is None else {**take, "words": words} if words else {**take, "quiet": True}

    return {name: {**slot, "takes": [await heard(t) for t in slot.get("takes") or []]} for name, slot in slots.items()}


async def take_record(media: MediaItem, *, take_id: str, label: str | None, marks: Any,
                      session: AsyncSession | None = None, patience: Patience | None = None) -> dict[str, Any]:
    """A stored take for ``media``, probing its file for length, size, rate and sound, and the words heard in it.

    What is written here stays with the video: one that was saved before its words were known keeps
    its captions as they were."""
    from productions import probe
    from productions.beats import find_beats

    path = Path(media.file_path)
    try:
        facts = await probe.probe_media(path)
    except Exception as exc:
        raise ValueError(f"Media {media.id} could not be read as a clip, still or sound: {exc}") from exc
    # How loud it is, so a program can ask for a level instead of working out a gain.
    sound = await probe.sound_facts(path, facts.get("duration")) if facts.get("has_audio") else None
    said = spoken_words(media)
    rhythm = await find_beats(path) if facts.get("kind") == "audio" and not said else None
    voice = facts.get("kind") == "audio" and not rhythm and not is_effect(media)
    words = await words_heard(session, int(media.id), patience=patience) if voice else []
    focus = await faces_center(session, int(media.id)) if facts.get("kind") in ("clip", "still") else None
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
        **({"said": said} if said else {}),
        **({"words": words} if words else {}),
        **({"effect": True} if facts.get("kind") == "audio" and is_effect(media) else {}),
        **({"rhythm": rhythm} if rhythm else {}),
        **({"focus": focus} if focus else {}),
        **({"sound": {k: sound[k] for k in ("lufs", "from", "to")}} if sound and sound.get("lufs") is not None else {}),
    }


async def add_takes(
    slot: dict[str, Any] | None,
    new_takes: list[tuple[MediaItem, str | None, Any]],
    *,
    replace: bool = False,
    session: AsyncSession | None = None,
    patience: Patience | None = None,
) -> dict[str, Any]:
    """The slot with ``new_takes`` (``(media, label, marks)``) appended, or replacing its takes.

    Take ids are ``t1``, ``t2``, ... and never reused within a slot: appending
    keeps every old id, replacing continues the numbering. A media already in
    the slot keeps its take (a new label or marks update it). ``patience`` is for
    a caller that fills several slots, so they share one wait for words.
    """
    patience = patience or Patience()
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
        takes.append(await take_record(media, take_id=f"t{number}", label=label, marks=marks, session=session, patience=patience))
        number += 1
    slot["takes"] = takes
    kinds = [t.get("kind") for t in takes if t.get("kind")]
    slot["kind"] = kinds[0] if kinds else slot.get("kind") or "clip"
    return slot


_facts_cache: dict[tuple[int, str], dict[str, Any]] = {}


async def with_hand_clips(session: AsyncSession, slots: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    """The slots as they are laid out: with the clips the person put in by hand, but those no longer there,
    and with what is known by now of the words in recorded voices."""
    clips = (edits or {}).get("clips") or {}
    if not clips:
        return await with_words(session, slots or {})
    out = dict(slots or {})
    for name, media_ids in clips.items():
        slot = copy.deepcopy(out.get(name)) if out.get(name) else {"takes": []}
        have = {t.get("media_id") for t in slot["takes"]}
        for media_id in media_ids or []:
            if media_id in have:
                continue
            media = await session.get(MediaItem, media_id)
            if media is None or media.deleted_at is not None or not media.file_path:
                continue
            key = (int(media.id), str(media.file_hash))
            facts = _facts_cache.get(key)
            if facts is None:
                try:
                    facts = await take_record(media, take_id="t1", label=None, marks=None, session=session)
                except ValueError:
                    continue
                if len(_facts_cache) > 2000:
                    _facts_cache.clear()
                _facts_cache[key] = facts
            number = next_take_number(slot["takes"])
            slot["takes"].append({**copy.deepcopy(facts), "id": f"t{number}", "label": f"Take {number}", "by_hand": True})
            have.add(media_id)
        if slot["takes"]:
            slot.setdefault("kind", slot["takes"][0]["kind"])
            out[name] = slot
    return await with_words(session, out)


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


async def read_draft(session: AsyncSession, asset_id: int) -> tuple[dict[str, Any] | None, str | None]:
    """The draft and its token, of one and the same writing."""
    text = await _draft_value(session, asset_id)
    if text is None:
        return None, None
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        value = None
    return normalize_edits(value.get("edits")) if isinstance(value, dict) else None, _draft_token(text)


async def get_draft(session: AsyncSession, asset_id: int) -> dict[str, Any] | None:
    return (await read_draft(session, asset_id))[0]


def _draft_token(value: str) -> str:
    """Which writing of a draft this is: its own mark, or one made of what it says when it was written before there were marks."""
    try:
        mark = json.loads(value).get("rev")
    except (TypeError, ValueError, AttributeError):
        mark = None
    return mark if isinstance(mark, str) else hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


async def _draft_value(session: AsyncSession, asset_id: int) -> str | None:
    # The column, not the row object: what is stored right now, whatever this session read before.
    return await session.scalar(select(UserPreference.value).where(UserPreference.key == draft_key(asset_id)))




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
    for key in HAND_ADDED:
        kept = _prune_flat(saved.get(key), draft.get(key))
        if kept:
            out[key] = kept
    if "order" in draft and draft["order"] != saved.get("order"):
        out["order"] = draft["order"]
    return out


async def put_draft(session: AsyncSession, asset_id: int, edits: Any) -> dict[str, Any]:
    clean = normalize_edits(edits)
    # Every writing is told apart from the one before, so that a save lets go only of the one it took.
    value = json.dumps({"edits": clean, "rev": uuid.uuid4().hex})
    row = await session.get(UserPreference, draft_key(asset_id))
    if row is None:
        session.add(UserPreference(key=draft_key(asset_id), value=value, updated_at=datetime.utcnow()))
    else:
        row.value = value
        row.updated_at = datetime.utcnow()
    await session.flush()
    return clean


async def delete_draft(session: AsyncSession, asset_id: int, token: str | None = None) -> bool:
    """Let go of the draft; with ``token``, only while it is still that writing of it."""
    value = await _draft_value(session, asset_id)
    if value is None or (token is not None and _draft_token(value) != token):
        return False
    done = await session.execute(delete(UserPreference).where(
        UserPreference.key == draft_key(asset_id), UserPreference.value == value))
    return done.rowcount > 0


def frames_cache_dir() -> Path:
    """Where the server keeps strips of clip frames (under the app's cache dir)."""
    import app_dirs

    path = Path(app_dirs.get_cache_dir()) / FRAMES_CACHE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


async def plan_frames(timeline: dict[str, Any]) -> None:
    """Plan the frames of every drawn item (words, graphics); they are drawn behind, near the playhead first."""
    from productions import frames

    await asyncio.to_thread(frames.plan_timeline, timeline)


def safe_program_name(filename: str | None) -> str:
    base = Path(str(filename or "video.py").replace("\\", "/")).name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-") or "video"
    return f"{stem}.py"

