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
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.dependencies import get_db_session
from core.logging import get_logger
from core.profile_context import get_current_profile
from database import AssetRevision, MediaItem
from productions import bundle as B

log = get_logger(__name__)

router = APIRouter(prefix="/api/productions", tags=["productions"])

DEFAULT_SAVE_NOTE = "Changed by hand"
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


class RevisionRequest(BaseModel):
    edits: Optional[dict[str, Any]] = None
    note: str = ""
    chat_id: Optional[int] = None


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
        raise HTTPException(status_code=400, detail="Not a video timeline")
    _bundle_cache[key] = loaded
    while len(_bundle_cache) > _CACHE_SIZE:
        _bundle_cache.popitem(last=False)
    return loaded


async def _run(stored: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    from productions import runner

    return await runner.run_program(
        program_source=str(stored.get("program_source") or ""),
        filename=str(stored.get("filename") or "video.py"),
        slots=stored.get("slots") or {},
        edits=edits,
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
        timeline = await _run(stored, edits)
    except runner.ProductionProgramError as exc:
        return _program_error(exc)
    await B.fill_text_images(timeline)
    return {"ok": True, "timeline": timeline}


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
    return {"asset_id": asset_id, "edits": edits}


@router.delete("/assets/{asset_id}/draft")
async def delete_draft(asset_id: int, session: AsyncSession = Depends(get_db_session)):
    deleted = await B.delete_draft(session, asset_id)
    await session.commit()
    return {"asset_id": asset_id, "deleted": deleted}


# ---------------------------------------------------------------------------
# Save version
# ---------------------------------------------------------------------------


async def _render(stored: dict[str, Any], edits: dict[str, Any], session: AsyncSession, media_id: int):
    """``(mp4 bytes, timeline, facts)`` for the stored program with ``edits``."""
    from productions import render, runner

    try:
        timeline = await _run(stored, edits)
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


async def _upload_mp4(data: bytes, source_item: MediaItem) -> int:
    from upload_service import UploadError, UploadService

    stem = Path(source_item.original_filename or source_item.file_path or f"video-{source_item.id}").stem
    try:
        uploaded, _ = await UploadService().upload_file(data, f"{stem}.mp4", materialize_asset=False)
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return int(uploaded.id)


async def _record(session: AsyncSession, *, media: MediaItem, stored: dict[str, Any], edits: dict[str, Any],
                  timeline: dict[str, Any], source_media_id: int) -> None:
    """Provenance, lineage, the program sidecar and take pins for a version saved by hand."""
    from generation_metadata import build_parameters, dump_generation_metadata
    from utils.lineage import propagate_tool_lineage, record_lineage_from_inputs

    source_inputs = [{"media_id": mid, "role": f"take:{slot}"} for slot, mid in B.used_take_media(timeline)]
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
    await B.attach_production_source(
        session, media=media, profile_id=get_current_profile(),
        program_source=str(stored.get("program_source") or ""),
        filename=str(stored.get("filename") or "video.py"),
        meta={"width": timeline.get("width"), "height": timeline.get("height"), "fps": timeline.get("fps")},
        edits=edits, slots=stored.get("slots") or {}, timeline=timeline,
    )


@router.post("/media/{media_id}/revision")
async def save_revision(media_id: int, body: RevisionRequest, session: AsyncSession = Depends(get_db_session)):
    """Render with the hand edits folded in and commit the next version of the asset; clears the draft."""
    from routes.scalable_images import _announce_version, _commit_version, _live_chat, _source_version

    source_item, source_revision, source_asset = await _source_version(session, media_id)
    chat = await _live_chat(session, body.chat_id)
    stored = await _bundle(session, media_id)
    edits = B.merged_edits(stored.get("edits"), body.edits)
    data, timeline, _facts = await _render(stored, edits, session, media_id)
    edits = B.drop_program_order(edits, timeline)
    new_media_id = await _upload_mp4(data, source_item)
    note = (body.note or "").strip() or DEFAULT_SAVE_NOTE
    asset_id = int(source_asset.id)

    async def record(_revision: AssetRevision) -> None:
        media = await session.get(MediaItem, new_media_id)
        if media is None:
            raise RuntimeError(f"Media item {new_media_id} not found after upload")
        await _record(session, media=media, stored=stored, edits=edits, timeline=timeline, source_media_id=media_id)
        await B.delete_draft(session, asset_id)

    media = await session.get(MediaItem, new_media_id)
    done = await _commit_version(
        session,
        media=media,
        source_media_id=media_id,
        source_asset=source_asset,
        source_revision=source_revision,
        note=note,
        as_new_asset=False,
        chat=chat,
        origin="video-edits",
        origin_type="video_edits_save",
        before_commit=record,
    )
    response = await _announce_version(done, media_id=new_media_id, as_new_asset=False, chat_id=body.chat_id)
    return response.model_dump()
