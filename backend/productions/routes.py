"""``/api/productions``: the live timeline, the program, text pictures, drafts and "Save version".

A video built from clips with a program plays in the side panel straight from
its takes. Every hand edit asks for a fresh timeline (fast: the program runs,
nothing renders); "Save version" renders once and commits the next version of
the asset, the way a print's "save version" does.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.dependencies import get_db_session
from core.logging import get_logger
from core.profile_context import get_current_profile
from database import AssetRevision, MediaItem
from productions import bundle as B
from productions import chats

log = get_logger(__name__)

router = APIRouter(prefix="/api/productions", tags=["productions"])

DEFAULT_SAVE_NOTE = "Changed by hand"
NEW_VIDEO = "New video"
_TEXT_KEY_RE = re.compile(r"^[0-9a-f]{1,64}$")
MAX_SPRITE_FRAMES = 64
MIN_SPRITE_HEIGHT, MAX_SPRITE_HEIGHT = 24, 160

# A version's stored program and takes never change, so the live timeline,
# called on every hand edit, reads each one once.
_CACHE_SIZE = 32
_bundle_cache: OrderedDict[tuple[str, int, str], dict[str, Any]] = OrderedDict()


class TimelineRequest(BaseModel):
    edits: Optional[dict[str, Any]] = None


class DraftBody(BaseModel):
    edits: Optional[dict[str, Any]] = None


class ComposeRequest(BaseModel):
    media_ids: list[int]
    project_id: Optional[int] = None
    chat_id: Optional[int] = None


class EditRequest(BaseModel):
    project_id: Optional[int] = None
    find_chat: bool = True


class RevisionRequest(BaseModel):
    edits: Optional[dict[str, Any]] = None
    note: str = ""
    chat_id: Optional[int] = None
    as_new_asset: bool = False


async def _bundle(session: AsyncSession, media_id: int) -> dict[str, Any]:
    media = await session.get(MediaItem, media_id)
    if media is None or media.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Media item not found")
    key = (get_current_profile(), int(media_id), str(media.file_hash))
    hit = _bundle_cache.get(key)
    if hit is not None:
        _bundle_cache.move_to_end(key)
        return hit
    try:
        loaded = await B.load_production_source(session, media_id, key[0])
    except B.ProductionSourceMissing:
        raise HTTPException(status_code=400, detail="Not a video")
    _bundle_cache[key] = loaded
    while len(_bundle_cache) > _CACHE_SIZE:
        _bundle_cache.popitem(last=False)
    return loaded


async def _run(session: AsyncSession, stored: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    from productions import runner

    return await runner.run_program(
        program_source=str(stored.get("program_source") or ""),
        filename=str(stored.get("filename") or "video.py"),
        slots=await B.with_hand_clips(session, stored.get("slots") or {}, edits),
        edits=edits,
        rules=stored.get("rules"),
    )


def _program_error(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "error": str(getattr(exc, "message", None) or exc), "line": getattr(exc, "line", None)}


@router.post("/media/{media_id}/timeline")
async def live_timeline(media_id: int, body: Optional[TimelineRequest] = None,
                        session: AsyncSession = Depends(get_db_session)):
    """The timeline with the draft edits merged over the version's saved ones. Program errors are 200s."""
    from productions import runner

    stored = await _bundle(session, media_id)
    edits = B.merged_edits(stored.get("edits"), body.edits if body is not None else None)
    try:
        timeline = await _run(session, stored, edits)
    except runner.ProductionProgramError as exc:
        return _program_error(exc)
    await B.fill_text_images(timeline)
    if stored.get("plain_clip"):
        timeline["plain_clip"] = True
    return {"ok": True, "timeline": timeline}


@router.get("/media/{media_id}/nearby")
async def media_nearby(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """What else was made where this video's clips were: other takes of a step, the sounds, newest first."""
    from database import MediaOwner

    stored = await _bundle(session, media_id)
    mine = {media_id, *B.take_media_ids(stored.get("slots") or {})}
    owned = select(MediaOwner.root_id).where(
        MediaOwner.root_kind == "chat", MediaOwner.media_id.in_(mine), MediaOwner.deleted_at.is_(None))
    ids = await session.scalars(select(MediaItem.id).where(
        MediaItem.deleted_at.is_(None),
        MediaItem.id.in_(select(MediaOwner.media_id).where(
            MediaOwner.root_kind == "chat", MediaOwner.root_id.in_(owned), MediaOwner.deleted_at.is_(None)))
        | MediaItem.id.in_(mine - {media_id})).order_by(MediaItem.id.desc()).limit(300))
    return {"media_ids": [int(i) for i in ids]}


_cuts_cache: OrderedDict[str, list[float]] = OrderedDict()


@router.get("/media/{media_id}/cuts")
async def cuts_in_clip(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """Where a clip that already has several shots in it cuts from one to the next, in seconds of the clip."""
    from productions import probe

    media = await session.get(MediaItem, media_id)
    if media is None or media.deleted_at is not None or not media.file_path or not Path(media.file_path).is_file():
        raise HTTPException(status_code=404, detail="Not a video")
    key = f"{media_id}:{media.file_hash}"
    if key not in _cuts_cache:
        try:
            facts = await probe.probe_media(Path(media.file_path))
            if facts.get("kind") != "clip" or not facts.get("duration"):
                raise HTTPException(status_code=404, detail="Not a video")
            _cuts_cache[key] = await probe.find_cuts(Path(media.file_path), float(facts["duration"]))
        except probe.ProbeError as exc:
            log.warning("Looking for cuts failed", media_id=media_id, error=str(exc))
            raise HTTPException(status_code=422, detail="Unable to look for cuts in this clip.")
        while len(_cuts_cache) > 256:
            _cuts_cache.popitem(last=False)
    return {"cuts": _cuts_cache[key]}


@router.get("/loudness")
async def loudness(media_ids: str, session: AsyncSession = Depends(get_db_session)):
    """How loud each clip's or sound file's own sound is, in LUFS; null for one with nothing to hear."""
    from productions import probe

    try:
        ids = list(dict.fromkeys(int(i) for i in media_ids.split(",") if i.strip()))[:200]
    except ValueError:
        raise HTTPException(status_code=422, detail="media_ids are numbers")
    rows = await session.execute(select(MediaItem.id, MediaItem.file_path).where(
        MediaItem.id.in_(ids), MediaItem.deleted_at.is_(None)))
    gate = asyncio.Semaphore(4)

    async def one(media_id: int, path: str | None):
        async with gate:
            facts = await probe.sound_facts(Path(path)) if path else None
        return str(media_id), (facts or {}).get("lufs")

    return {"levels": dict(await asyncio.gather(*(one(i, p) for i, p in rows.all())))}


_peaks_cache: OrderedDict[str, bytes] = OrderedDict()


@router.get("/media/{media_id}/peaks")
async def sound_outline(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """The outline of a clip's own sound, for the strip: one byte for each 1/60 of a second."""
    from productions import probe

    media = await session.get(MediaItem, media_id)
    if media is None or media.deleted_at is not None or not media.file_path or not Path(media.file_path).is_file():
        raise HTTPException(status_code=404, detail="Not a clip")
    key = f"{media_id}:{media.file_hash}"
    if key not in _peaks_cache:
        _peaks_cache[key] = await probe.sound_peaks(Path(media.file_path))
        while len(_peaks_cache) > 256:
            _peaks_cache.popitem(last=False)
    return Response(_peaks_cache[key], media_type="application/octet-stream",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.get("/media/{media_id}/beats")
async def beats(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """When the beats of a piece of music are heard, in seconds of the recording; none without a steady beat."""
    from productions.beats import find_beats

    media = await session.get(MediaItem, media_id)
    if media is None or media.deleted_at is not None or not media.file_path or not Path(media.file_path).is_file():
        raise HTTPException(status_code=404, detail="Not a sound")
    return await find_beats(Path(media.file_path)) or {"bpm": None, "beats": []}


@router.get("/media/{media_id}/program")
async def program_source(media_id: int, session: AsyncSession = Depends(get_db_session)):
    stored = await _bundle(session, media_id)
    return {"filename": stored.get("filename") or "video.py", "source": stored.get("program_source") or ""}


@router.get("/media/{media_id}/frames")
async def frames_sprite(media_id: int, count: int = 12, height: int = 64,
                        session: AsyncSession = Depends(get_db_session)):
    """A JPEG strip of ``count`` frames of a clip, evenly spaced, each ``height`` pixels tall."""
    from productions import probe, render
    from utils.query_builder import VIDEO_FORMATS

    count = min(max(int(count), 1), MAX_SPRITE_FRAMES)
    height = min(max(int(height), MIN_SPRITE_HEIGHT), MAX_SPRITE_HEIGHT)
    media = await session.get(MediaItem, media_id)
    if (media is None or media.deleted_at is not None or str(media.file_format or "").lower() not in VIDEO_FORMATS
            or not media.file_path or not Path(media.file_path).is_file()):
        raise HTTPException(status_code=404, detail="Not a video")
    digest = str(media.file_hash or "")
    if not _TEXT_KEY_RE.match(digest):
        digest = hashlib.sha256(f"{media.id}:{digest}".encode()).hexdigest()
    out = B.frames_cache_dir() / f"{digest}-{count}-{height}.jpg"
    if not out.is_file():
        try:
            facts = await probe.probe_media(Path(media.file_path))
        except Exception:
            raise HTTPException(status_code=404, detail="Not a video")
        if facts.get("kind") != "clip" or not facts.get("duration"):
            raise HTTPException(status_code=404, detail="Not a video")
        try:
            await render.render_frames_sprite(
                Path(media.file_path), out, duration=float(facts["duration"]), width=facts.get("width") or 0,
                height=facts.get("height") or 0, count=count, frame_height=height)
        except render.ProductionRenderError as exc:
            log.warning("Video frames failed", media_id=media_id, error=str(exc))
            raise HTTPException(status_code=422, detail="Unable to read frames from this clip.")
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.get("/text/{key}.png")
async def text_picture(key: str):
    from productions import text

    if not _TEXT_KEY_RE.match(key):
        raise HTTPException(status_code=404, detail="Not found")
    path = Path(text.text_image_path(B.text_cache_dir(), key))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})


class FramesStatusRequest(BaseModel):
    token: str
    t: float = 0.0
    since: int = 0
    # The playhead was put here by hand (a scrub or a click): its frames are drawn before anything else.
    exact: bool = False


@router.get("/frame/{key}.png")
async def drawn_frame(key: str):
    """One frame of a drawn element (words, shapes, ...): a PNG the size of the element's rect."""
    from productions import frames

    if not frames.is_key(key):
        raise HTTPException(status_code=404, detail="Not found")
    path = frames.frame_path(key)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not drawn yet")
    frames.renderer().store.touch(key)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.post("/frames/status")
async def drawn_frames_status(body: FramesStatusRequest):
    """Which of a timeline's frames are drawn, after the first `since`; also says where the playhead is."""
    from productions import frames

    r = frames.renderer()
    known = r.focus(body.token, body.t, exact=body.exact)
    status = r.status(body.token, body.since) if known else None
    if status is None:
        return {"known": False}
    return {"known": True, **status}


@router.get("/fonts")
async def video_fonts():
    """The fonts words can be set in, by role, and the named looks to start from."""
    from productions import looks

    return {"fonts": looks.font_catalog(), "looks": [{"id": k, "name": looks.LOOK_NAMES[k]} for k in looks.LOOKS],
            "gradients": looks.GRADIENTS, "weights": looks.WEIGHT_NAMES}


@router.get("/fonts/names.png")
async def video_font_names():
    """Each font's name set in itself, one row each in the order of ``/fonts``: for the font menu."""
    from productions import frames, graphics

    path = frames.cache_dir() / f"font-names-{graphics.ENGINE_VERSION}-{graphics.FONT_NAMES_ROW}.png"
    if not path.is_file():
        await asyncio.to_thread(graphics.font_names, path)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.post("/media/{media_id}/edit")
async def edit_video(media_id: int, body: Optional[EditRequest] = None,
                     session: AsyncSession = Depends(get_db_session)):
    """What the editor needs for a video shown anywhere: its asset, and with ``find_chat`` a chat to edit it in.

    That is the video's own chat when it still has one; ``unused`` says it is a fresh one.

    A clip a chat made but the library does not hold yet joins the library: it is about to be worked on.
    """
    from asset_service import create_asset_from_media

    body = body or EditRequest()
    await _bundle(session, media_id)
    asset_id = await B.asset_id_for_media(session, media_id)
    if asset_id is None:
        asset = await create_asset_from_media(session, media_id=media_id, origin_type="video_edit",
                                              idempotency_key=f"video-edit:{media_id}")
        if body.project_id is not None:
            from project_service import attach_media_to_projects

            await attach_media_to_projects(session, [body.project_id], media_id)
        await session.commit()
        asset_id = int(asset.id)
    out = {"asset_id": asset_id}
    if body.find_chat:
        own = await chats.own_chat(session, asset_id)
        out["unused"] = own is None
        if own is not None:
            return {**out, "chat_id": own}
        try:
            out["chat_id"] = await chats.open_chat(session, asset_id, project_id=body.project_id)
        except LookupError:
            raise HTTPException(status_code=404, detail="Video not found")
    return out


class TitleBody(BaseModel):
    title: str = ""


@router.put("/assets/{asset_id}/title")
async def rename_video(asset_id: int, body: TitleBody, session: AsyncSession = Depends(get_db_session)):
    from database import Asset
    from utils.websocket import ws_manager

    asset = await session.get(Asset, asset_id)
    if asset is None or asset.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Video not found")
    was = asset.title
    asset.title = body.title.strip()[:120] or None
    # A chat that only had the video's name, or none of its own, goes by the new one.
    renamed = []
    if asset.title:
        from database import Chat, ChatItem

        renamed = list(await session.scalars(select(Chat).where(
            Chat.deleted_at.is_(None), Chat.name.in_([n for n in (was, NEW_VIDEO, chats.FALLBACK_NAME) if n]),
            Chat.id.in_(select(ChatItem.chat_id).where(ChatItem.asset_id == asset_id)))))
        for chat in renamed:
            chat.name = asset.title
    await session.commit()
    for chat in renamed:
        await ws_manager.broadcast("chat_updated", {"chat_id": chat.id, "chat": chat.to_dict()})
    await ws_manager.broadcast("assets_updated", {"asset_ids": [asset_id], "fields": ["title"]})
    return {"asset_id": asset_id, "title": asset.title}


# ---------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------


@router.get("/assets/{asset_id}/draft")
async def get_draft(asset_id: int, session: AsyncSession = Depends(get_db_session)):
    """The person's unsaved hand edits, minus what the current version has already saved."""
    draft = await B.get_draft(session, asset_id)
    if draft is not None:
        try:
            stored = await _bundle(session, await B.current_media_id(session, asset_id))
        except Exception:  # not one of these videos (any more): leave the draft as it is
            stored = None
        if stored is not None:
            pruned = B.prune_draft(stored.get("edits"), draft)
            if pruned != draft:
                draft = pruned
                if B.has_edits(draft):
                    await B.put_draft(session, asset_id, draft)
                else:
                    await B.delete_draft(session, asset_id)
                    draft = None
                await session.commit()
    return {"asset_id": asset_id, "edits": draft}


@router.put("/assets/{asset_id}/draft")
async def put_draft(asset_id: int, body: DraftBody, session: AsyncSession = Depends(get_db_session)):
    edits = await B.put_draft(session, asset_id, body.edits)
    await session.commit()
    if B.has_edits(edits):
        await chats.keep_for_asset(session, asset_id)
    return {"asset_id": asset_id, "edits": edits}


@router.delete("/assets/{asset_id}/draft")
async def delete_draft(asset_id: int, session: AsyncSession = Depends(get_db_session)):
    deleted = await B.delete_draft(session, asset_id)
    await session.commit()
    return {"asset_id": asset_id, "deleted": deleted}


# ---------------------------------------------------------------------------
# Save version
# ---------------------------------------------------------------------------


async def _render(stored: dict[str, Any], edits: dict[str, Any], session: AsyncSession, media_id: int | None):
    """``(mp4 bytes, timeline, facts)`` for the stored program with ``edits``."""
    from productions import render, runner

    try:
        timeline = await _run(session, stored, edits)
    except runner.ProductionProgramError as exc:
        detail = _program_error(exc)
        raise HTTPException(status_code=422, detail={"error": detail["error"], "line": detail["line"]})
    await B.fill_text_images(timeline)
    try:
        paths = await B.resolve_media_paths(session, [mid for _, mid in B.used_take_media(timeline)])
    except B.ProductionMediaMissing as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    with tempfile.TemporaryDirectory(prefix="video-render-") as tmp:
        out = Path(tmp) / "out.mp4"
        try:
            facts = await render.render_timeline(timeline, media_paths=paths, text_dir=B.text_cache_dir(), out_path=out)
        except render.ProductionRenderError as exc:
            log.warning("Video render failed", media_id=media_id, error=str(exc))
            raise HTTPException(status_code=422, detail="Unable to render this video with these changes.")
        data = await asyncio.to_thread(out.read_bytes)
    return data, timeline, facts


@router.post("/media/{media_id}/tighten")
async def tighten_voice(media_id: int, start: float = 0.0, end: Optional[float] = None,
                        session: AsyncSession = Depends(get_db_session)):
    """The voice (from ``start`` to ``end``) again without its long pauses, as a sound of its own; ``media_id`` is null when it has none."""
    from productions import probe
    from upload_service import UploadError, UploadService
    from utils.lineage import record_lineage_from_inputs

    media = await session.get(MediaItem, media_id)
    if media is None or media.deleted_at is not None or not media.file_path or not Path(media.file_path).is_file():
        raise HTTPException(status_code=404, detail="Not a sound")
    with tempfile.TemporaryDirectory(prefix="voice-") as tmp:
        out = Path(tmp) / "voice.wav"
        try:
            before, after = await probe.tighten(Path(media.file_path), out, start=start, end=end)
        except probe.ProbeError as exc:
            log.warning("Taking out pauses failed", media_id=media_id, error=str(exc))
            raise HTTPException(status_code=422, detail="Unable to take the pauses out of this sound.")
        if after >= before:
            return {"media_id": None, "before": before, "after": before}
        data = await asyncio.to_thread(out.read_bytes)
    try:
        made, _ = await UploadService().upload_file(data, "voice without pauses.wav", materialize_asset=False)
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await record_lineage_from_inputs(session, int(made.id), [{"media_id": media_id, "role": "source"}], B.TOOL_ID)
    await session.commit()
    return {"media_id": int(made.id), "before": round(before, 2), "after": round(after, 2)}


async def _copy_title(session: AsyncSession, title: str) -> str:
    """"Reel copy", then "Reel copy 2", never "Reel copy copy"."""
    from database import Asset

    stem = re.sub(r" copy( \d+)?$", "", title)
    taken = set(await session.scalars(select(Asset.title).where(
        Asset.title.startswith(f"{stem} copy", autoescape=True), Asset.deleted_at.is_(None))))
    names = [f"{stem} copy", *(f"{stem} copy {n}" for n in range(2, len(taken) + 3))]
    return next(name for name in names if name not in taken)


async def _upload_mp4(data: bytes, source_item: MediaItem | None, title: str | None = None) -> int:
    from upload_service import UploadError, UploadService

    named = re.sub(r"[^\w -]+", "", title or "").strip()[:80]
    stem = named or "video" if source_item is None or named else Path(
        source_item.original_filename or source_item.file_path or f"video-{source_item.id}").stem
    try:
        uploaded, _ = await UploadService().upload_file(data, f"{stem}.mp4", materialize_asset=False)
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return int(uploaded.id)


async def _record(session: AsyncSession, *, media: MediaItem, stored: dict[str, Any], edits: dict[str, Any],
                  timeline: dict[str, Any], source_media_id: int | None) -> None:
    """Provenance, lineage, the program sidecar and take pins for a version saved by hand."""
    from generation_metadata import build_parameters, dump_generation_metadata
    from utils.lineage import propagate_tool_lineage, record_lineage_from_inputs

    source_inputs = [{"media_id": mid, "role": f"take:{slot}"} for slot, mid in B.used_take_media(timeline)]
    if source_media_id is not None:
        source_inputs.append({"media_id": int(source_media_id), "role": "rerender_source"})
    params = {p.get("name"): p.get("value") for p in timeline.get("params") or [] if isinstance(p, dict)}
    params["program"] = stored.get("filename") or "video.py"
    media.tool_id = B.TOOL_ID
    media.generation_metadata = dump_generation_metadata(
        task_type=B.TOOL_ID, source="stimma", tool_id=B.TOOL_ID,
        parameters=build_parameters(params), source_inputs=source_inputs,
    )
    await record_lineage_from_inputs(session, media.id, source_inputs, B.TOOL_ID)
    await propagate_tool_lineage(session, media.id, [s["media_id"] for s in source_inputs], own_tool_id=B.TOOL_ID)
    slots = await B.with_hand_clips(session, stored.get("slots") or {}, edits)
    await B.attach_production_source(
        session, media=media, profile_id=get_current_profile(),
        program_source=str(stored.get("program_source") or ""),
        filename=str(stored.get("filename") or "video.py"),
        meta={"width": timeline.get("width"), "height": timeline.get("height"), "fps": timeline.get("fps")},
        edits=edits, slots=slots, timeline=timeline,
    )


@router.post("/media/{media_id}/revision")
async def save_revision(media_id: int, body: RevisionRequest, session: AsyncSession = Depends(get_db_session)):
    """Render with the hand edits folded in and commit the next version of the asset, or a video of its own; clears the draft."""
    from routes.scalable_images import _announce_version, _commit_version, _live_chat, _source_version

    source_item, source_revision, source_asset = await _source_version(session, media_id)
    chat = await _live_chat(session, body.chat_id)
    await chats.keep(session, chat, name=True)
    stored = await _bundle(session, media_id)
    edits = B.merged_edits(stored.get("edits"), body.edits)
    data, timeline, _facts = await _render(stored, edits, session, media_id)
    edits = B.drop_program_order(edits, timeline)
    new_media_id = await _upload_mp4(data, source_item, source_asset.title)
    note = (body.note or "").strip() or DEFAULT_SAVE_NOTE
    asset_id = int(source_asset.id)

    async def record(_revision: AssetRevision) -> None:
        media = await session.get(MediaItem, new_media_id)
        if media is None:
            raise RuntimeError(f"Media item {new_media_id} not found after upload")
        await _record(session, media=media, stored=stored, edits=edits, timeline=timeline, source_media_id=media_id)
        if not (body.as_new_asset and body.edits is None):
            await B.delete_draft(session, asset_id)  # a plain copy leaves unsaved changes where they are

    media = await session.get(MediaItem, new_media_id)
    done = await _commit_version(
        session,
        media=media,
        source_media_id=media_id,
        source_asset=source_asset,
        source_revision=source_revision,
        note=note,
        as_new_asset=body.as_new_asset,
        chat=chat,
        origin="video-edits",
        origin_type="video_edits_save",
        before_commit=record,
    )
    if body.as_new_asset and source_asset.title and not done.target_asset.title:
        done.target_asset.title = await _copy_title(session, source_asset.title)
        await session.commit()
        await session.refresh(done.committed)
    response = await _announce_version(done, media_id=new_media_id, as_new_asset=body.as_new_asset, chat_id=body.chat_id)
    return response.model_dump()


@router.post("/compose")
async def compose_video(body: ComposeRequest, session: AsyncSession = Depends(get_db_session)):
    """A new video that plays the picked clips and pictures one after another."""
    from asset_service import create_asset_from_media
    from productions.compose import compose_bundle
    from routes.scalable_images import _drop_provisional_owner, _live_chat
    from utils.websocket import ws_manager

    chat = await _live_chat(session, body.chat_id)
    try:
        stored = await compose_bundle(session, body.media_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    edits = B.empty_edits()
    data, timeline, _facts = await _render(stored, edits, session, None)
    media_id = await _upload_mp4(data, None)
    try:
        media = await session.get(MediaItem, media_id)
        await _record(session, media=media, stored=stored, edits=edits, timeline=timeline, source_media_id=None)
        asset = await create_asset_from_media(
            session, media_id=media_id, title=(chat.name if chat is not None else None) or NEW_VIDEO, origin_type="video_from_clips", idempotency_key=f"video-from-clips:{media_id}",
        )
        if body.project_id is not None:
            from project_service import attach_media_to_projects

            await attach_media_to_projects(session, [body.project_id], media_id)
        await _drop_provisional_owner(session, media_id)
        item = None
        if chat is not None:
            item = chats.video_item(chat, asset, await session.get(AssetRevision, asset.current_revision_id), media)
            session.add(item)
            await session.flush()
            media.chat_item_id = item.id
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    asset_id = int(asset.id)
    if item is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": item.to_dict()})
    await ws_manager.broadcast("asset_created", {
        "asset_id": asset_id, "revision_id": int(asset.current_revision_id), "media_id": media_id,
    })
    return {"asset_id": asset_id, "media_id": media_id}
