"""Controls on Scalable Images: live preview, saving a version, and the palette library.

A person turns a Scalable Image's declared props ("controls") directly. Preview
renders the version's program with the changed props and saves nothing; saving
renders at the version's own size and commits a new revision (or a new asset).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.dependencies import get_db_session
from core.logging import get_logger
from core.profile_context import get_current_profile
from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, MediaOwner
from scalable_image_bundle import (
    LoadedScalableSource,
    ScalableSourceMissingInputError,
    attach_scalable_source,
    clean_named_palettes,
    doodla_props_to_input_specs,
    load_scalable_source,
    matching_palette,
    merge_scalable_props,
    read_pinned_font_snapshots,
    stored_render_sizing,
)
from scalable_image_worker import (
    DEFAULT_PREVIEW_TIMEOUT,
    DEFAULT_RENDER_TIMEOUT,
    ScalableImageTimeoutError,
    ScalableImageWorkerError,
    run_scalable_worker,
)
from utils.websocket import ws_manager

log = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["scalable_images"])

PREVIEW_MIN_EDGE = 64
PREVIEW_MAX_EDGE = 2560
PREVIEW_CONCURRENCY = 2
SCALABLE_TOOL_ID = "scalable_image"
DEFAULT_SAVE_NOTE = "Changed by hand"

# ---------------------------------------------------------------------------
# Shared with the export route
# ---------------------------------------------------------------------------

_SOURCE_CACHE_SIZE = 16
_source_cache: OrderedDict[tuple[str, int], LoadedScalableSource] = OrderedDict()


def _source_still_on_disk(loaded: LoadedScalableSource) -> bool:
    paths: list[str] = [str(f.get("path") or "") for f in loaded.pinned_fonts]
    for value in loaded.staged_images.values():
        paths.extend(value if isinstance(value, list) else [value])
    return all(p and Path(p).is_file() for p in paths)


async def load_scalable_source_or_http(
    session: AsyncSession,
    media_id: int,
    *,
    cached: bool = False,
) -> LoadedScalableSource:
    """Load a version's source bundle, mapping "not scalable" to 400 and a missing input to 422.

    ``cached`` reuses an earlier load of the same media (a version's bundle never
    changes), so a drag of a control does not re-verify fonts on every request.
    """
    profile_id = get_current_profile()
    key = (profile_id, int(media_id))
    if cached:
        hit = _source_cache.get(key)
        if hit is not None and _source_still_on_disk(hit):
            _source_cache.move_to_end(key)
            return hit
        _source_cache.pop(key, None)
    try:
        loaded = await load_scalable_source(session, media_id, profile_id)
    except ScalableSourceMissingInputError as exc:
        log.warning("Scalable image missing pinned input", media_id=media_id, error=str(exc))
        raise HTTPException(
            status_code=422,
            detail="This Scalable Image is missing a required source asset or font and cannot be rendered.",
        )
    if loaded is None:
        raise HTTPException(status_code=400, detail="Not a scalable image")
    if cached:
        _source_cache[key] = loaded
        while len(_source_cache) > _SOURCE_CACHE_SIZE:
            _source_cache.popitem(last=False)
    return loaded


def _worker_error_to_http(exc: ScalableImageWorkerError, media_id: int, what: str) -> HTTPException:
    if isinstance(exc, ScalableImageTimeoutError):
        log.warning(f"Scalable image {what} timed out", media_id=media_id)
        return HTTPException(status_code=504, detail="Drawing this image took too long.")
    log.warning(
        f"Scalable image {what} failed",
        media_id=media_id,
        error_type=exc.error_type,
        error=str(exc),
    )
    return HTTPException(status_code=422, detail="Unable to draw this Scalable Image with these settings.")


async def _get_media_or_404(session: AsyncSession, media_id: int) -> MediaItem:
    item = await session.scalar(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Media item not found")
    return item


async def _revision_of(session: AsyncSession, media_id: int) -> Optional[AssetRevision]:
    return await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )


async def _resolve_prop_overrides(
    session: AsyncSession,
    loaded: LoadedScalableSource,
    props: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Split posted props into ``(plain, staged_images, pinned_media)`` overrides.

    An image prop is ``{"media_id": n}`` (or a list of them for a list prop) and
    must name media this profile can read. Unknown prop names are a 422.
    """
    schema = loaded.bundle.get("props_schema") or {}
    unknown = sorted(k for k in props if k not in schema)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown control: {', '.join(unknown)}")

    plain: dict[str, Any] = {}
    staged: dict[str, Any] = {}
    pinned: dict[str, Any] = {}

    async def stage(ref: Any, name: str) -> tuple[str, int]:
        mid = ref.get("media_id") if isinstance(ref, dict) else None
        if isinstance(mid, bool) or not isinstance(mid, int):
            raise HTTPException(status_code=422, detail=f"Control '{name}' takes {{\"media_id\": <id>}}")
        media = await session.scalar(
            select(MediaItem).where(MediaItem.id == mid, MediaItem.ephemeral_run_id.is_(None))
        )
        if media is None or not media.file_path or not Path(media.file_path).is_file():
            raise HTTPException(status_code=422, detail=f"Image {mid} for control '{name}' is unavailable")
        return str(Path(media.file_path).resolve()), int(media.id)

    for name, value in props.items():
        kind = (schema.get(name) or {}).get("type")
        if value is None or kind not in ("media", "list[media]"):
            plain[name] = value
        elif kind == "media":
            staged[name], pinned[name] = await stage(value, name)
        else:
            if not isinstance(value, list):
                raise HTTPException(status_code=422, detail=f"Control '{name}' takes a list of images")
            pairs = [await stage(ref, name) for ref in value]
            staged[name] = [p for p, _ in pairs]
            pinned[name] = [m for _, m in pairs]
    return plain, staged, pinned


def _worker_request(
    loaded: LoadedScalableSource,
    plain: dict[str, Any],
    staged: dict[str, Any],
    overlay: dict[str, Any],
    **sizing: Any,
) -> dict[str, Any]:
    """The worker request for the stored program with merged props.

    The worker applies top-level ``seed``/``t`` over the props of those names,
    so a changed ``seed`` or ``t`` in the posted ``overlay`` becomes the
    top-level value; otherwise the stored one applies, as ``draw.rerender`` does.
    """
    bundle = loaded.bundle
    seed = overlay.get("seed")
    t = overlay.get("t")
    return {
        "program_source": bundle["program_source"],
        "filename": bundle.get("filename") or "program.py",
        "program_name": bundle.get("program_name"),
        "props": plain,
        "staged_images": staged,
        "pinned_fonts": loaded.pinned_fonts,
        "seed": bundle.get("seed") if seed is None else seed,
        "t": bundle.get("t") if t is None else t,
        "format": "png",
        "facts": False,
        **sizing,
    }


async def _render_png(request: dict[str, Any], timeout: float) -> tuple[bytes, dict[str, Any], int]:
    """Run the worker into a temp dir; return ``(png_bytes, response, wall_ms)``."""
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="stimma-scalable-controls-") as tmp_dir:
        out_path = Path(tmp_dir).resolve() / "render.png"
        request = {**request, "output_path": str(out_path), "output_root": str(out_path.parent)}
        resp = await run_scalable_worker(request, timeout=timeout)
        data = await asyncio.to_thread(out_path.read_bytes)
    return data, resp, int(round((time.perf_counter() - started) * 1000))


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


class ScalablePreviewRequest(BaseModel):
    props: dict[str, Any] = {}
    long_edge: int


_preview_inflight: dict[tuple[str, int], asyncio.Task] = {}
# The newest request order that has claimed each (profile, asset). Orders are
# taken on arrival, so a request that is slow to load cannot displace a newer one.
_preview_latest: dict[tuple[str, int], int] = {}
_preview_order = itertools.count(1)
_preview_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _preview_semaphore() -> asyncio.Semaphore:
    """The global cap on concurrent preview renders, bound to the running loop."""
    global _preview_slots
    loop = asyncio.get_running_loop()
    if _preview_slots is None or _preview_slots[0] is not loop:
        _preview_slots = (loop, asyncio.Semaphore(PREVIEW_CONCURRENCY))
    return _preview_slots[1]


async def _render_preview(request: dict[str, Any]) -> tuple[bytes, int]:
    async with _preview_semaphore():
        data, _, ms = await _render_png(request, DEFAULT_PREVIEW_TIMEOUT)
    return data, ms


@router.post("/media/{media_id}/scalable-preview")
async def scalable_preview(
    media_id: int,
    body: ScalablePreviewRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    """Render a version with changed controls as PNG. Saves nothing.

    A newer preview for the same asset cancels this one (409). Header
    ``X-Render-Ms`` is the render's wall time including worker start.
    """
    # Order by arrival, before anything awaits.
    order = next(_preview_order)
    await _get_media_or_404(session, media_id)
    loaded = await load_scalable_source_or_http(session, media_id, cached=True)
    overlay = body.props or {}
    plain_ov, staged_ov, _ = await _resolve_prop_overrides(session, loaded, overlay)
    plain, staged, _ = merge_scalable_props(loaded, plain_ov, staged_ov)
    # Latest wins per (profile, asset); media outside any asset is keyed on its own id.
    revision = await _revision_of(session, media_id)
    key = (get_current_profile(), revision.asset_id if revision is not None else -int(media_id))
    # Release the connection while the worker runs; nothing below touches the database.
    await session.close()

    long_edge = max(PREVIEW_MIN_EDGE, min(PREVIEW_MAX_EDGE, int(body.long_edge)))
    worker_request = _worker_request(loaded, plain, staged, overlay, mode="preview", long_edge=long_edge)
    # No await from here to registering the task, so the check and the claim are atomic.
    if _preview_latest.get(key, 0) > order:
        raise HTTPException(status_code=409, detail="Replaced by a newer preview")
    _preview_latest[key] = order
    previous = _preview_inflight.get(key)
    if previous is not None and not previous.done():
        previous.cancel()
    task = asyncio.create_task(_render_preview(worker_request))
    _preview_inflight[key] = task
    client_left = False
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.25)
            if not task.done() and await request.is_disconnected():
                client_left = True
                break
    finally:
        # Every early exit (client gone, cancelled, error) stops the render it owns.
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
        if _preview_inflight.get(key) is task:
            _preview_inflight.pop(key, None)

    if client_left:
        return Response(status_code=499)
    if task.cancelled():
        raise HTTPException(status_code=409, detail="Replaced by a newer preview")
    try:
        data, ms = task.result()
    except ScalableImageWorkerError as exc:
        raise _worker_error_to_http(exc, media_id, "preview")
    return Response(content=data, media_type="image/png", headers={"X-Render-Ms": str(ms)})


# ---------------------------------------------------------------------------
# Save a version
# ---------------------------------------------------------------------------


class BrowsedPalette(BaseModel):
    name: str
    colors: list[str]


class ScalableRevisionRequest(BaseModel):
    props: dict[str, Any] = {}
    note: str = ""
    as_new_asset: bool = False
    palette: Optional[BrowsedPalette] = None
    chat_id: Optional[int] = None


class ScalableRevisionResponse(BaseModel):
    asset_id: int
    revision_id: int
    media_id: int
    revision_number: int
    note: str


@router.post("/media/{media_id}/scalable-revision", response_model=ScalableRevisionResponse)
async def save_scalable_revision(
    media_id: int,
    body: ScalableRevisionRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Render changed controls at the version's own size and save a new revision or asset."""
    from asset_association_service import clear_asset_expiration
    from asset_service import commit_revision, create_asset_from_media
    from generation_metadata import build_parameters, dump_generation_metadata
    from media_actions import EDITED, record_media_action
    from upload_service import UploadError, UploadService
    from utils.lineage import propagate_tool_lineage, record_lineage_from_inputs

    source_item = await _get_media_or_404(session, media_id)
    source_revision = await _revision_of(session, media_id)
    if source_revision is None:
        raise HTTPException(status_code=400, detail="This image is not a saved version of an asset")
    source_asset = await session.get(Asset, source_revision.asset_id)
    if source_asset is None or source_asset.deleted_at is not None or source_asset.state != "active":
        raise HTTPException(status_code=409, detail="The asset is unavailable")
    chat = None
    if body.chat_id is not None:
        chat = await session.get(Chat, body.chat_id)
        if chat is None or chat.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Chat not found")

    loaded = await load_scalable_source_or_http(session, media_id, cached=True)
    overlay = body.props or {}
    plain_ov, staged_ov, pinned_ov = await _resolve_prop_overrides(session, loaded, overlay)
    plain, staged, pinned = merge_scalable_props(loaded, plain_ov, staged_ov, pinned_ov)
    bundle = loaded.bundle
    sizing = stored_render_sizing(bundle, source_item.width)
    try:
        font_snapshots = await read_pinned_font_snapshots(loaded)
    except ScalableSourceMissingInputError:
        raise HTTPException(
            status_code=422,
            detail="This Scalable Image is missing a required source asset or font and cannot be rendered.",
        )

    try:
        png_bytes, resp, render_ms = await _render_png(
            _worker_request(loaded, plain, staged, overlay, mode="render", **sizing),
            DEFAULT_RENDER_TIMEOUT,
        )
    except ScalableImageWorkerError as exc:
        raise _worker_error_to_http(exc, media_id, "save")

    stem = Path(source_item.original_filename or source_item.file_path or f"image-{media_id}").stem
    try:
        uploaded, _ = await UploadService().upload_file(png_bytes, f"{stem}.png", materialize_asset=False)
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    new_props_schema = bundle.get("props_schema") or {}
    note = (body.note or "").strip() or DEFAULT_SAVE_NOTE
    try:
        # As save-edit does: take the asset's writer lock only after the upload,
        # then judge availability and "From version N" on fresh rows.
        from routes.media import _lock_editor_asset

        source_asset = await _lock_editor_asset(session, source_revision.asset_id)
        if source_asset is None or source_asset.deleted_at is not None or source_asset.state != "active":
            raise HTTPException(status_code=409, detail="The asset is unavailable")
        source_revision = await session.get(AssetRevision, source_revision.id, populate_existing=True)
        if source_revision is None or source_revision.deleted_at is not None:
            raise HTTPException(status_code=409, detail="This version is no longer available")
        if not body.as_new_asset and source_asset.current_revision_id != source_revision.id:
            note = f"From version {source_revision.revision_number} · {note}"
        if chat is not None:
            chat = await session.get(Chat, chat.id, populate_existing=True)
            if chat is None or chat.deleted_at is not None:
                raise HTTPException(status_code=404, detail="Chat not found")

        media = await session.get(MediaItem, uploaded.id)
        if media is None:
            raise RuntimeError(f"Media item {uploaded.id} not found after upload")

        # Provenance and lineage, as a re-render from the agent records them.
        source_inputs: list[dict[str, Any]] = []
        for prop_name, ref in pinned.items():
            for mid in (ref if isinstance(ref, list) else [ref]):
                if mid is not None:
                    source_inputs.append({"media_id": int(mid), "role": f"prop:{prop_name}"})
        source_inputs.append({"media_id": media_id, "role": "rerender_source"})
        params = dict(resp.get("resolved_props") or {})
        params["program_name"] = resp.get("program_name")
        if resp.get("dpi") is not None:
            params["dpi"] = resp["dpi"]
        seed = params.pop("seed", resp.get("seed"))
        media.tool_id = SCALABLE_TOOL_ID
        media.generation_metadata = dump_generation_metadata(
            task_type=SCALABLE_TOOL_ID,
            source="stimma",
            tool_id=SCALABLE_TOOL_ID,
            parameters=build_parameters(params, **({"seed": seed} if seed is not None else {})),
            source_inputs=source_inputs,
        )
        await record_lineage_from_inputs(session, media.id, source_inputs, SCALABLE_TOOL_ID)
        await propagate_tool_lineage(
            session, media.id, [s["media_id"] for s in source_inputs], own_tool_id=SCALABLE_TOOL_ID,
        )

        new_props_schema = doodla_props_to_input_specs(resp.get("dd_props") or []) or new_props_schema
        # A browsed palette, or the source's own when none is given, is kept
        # only while its colors are still the color props' values.
        requested_palette = body.palette.model_dump() if body.palette is not None else bundle.get("palette")
        palette = matching_palette(requested_palette, resp.get("resolved_props") or {}, new_props_schema)
        await attach_scalable_source(
            session,
            media=media,
            profile_id=get_current_profile(),
            program_source=str(bundle["program_source"]),
            filename=str(bundle.get("filename") or "program.py"),
            worker_result=resp,
            pinned_media=pinned,
            font_snapshots=font_snapshots,
            render_sizing=sizing,
            palettes=clean_named_palettes(bundle.get("palettes"), new_props_schema, strict=False),
            palette=palette,
            render_cost={"ms": render_ms, "width": int(resp["width"]), "height": int(resp["height"])},
        )

        await clear_asset_expiration(session, source_asset.id)
        new_asset_project_ids: list[int] = []
        if body.as_new_asset:
            target_asset = await create_asset_from_media(
                session,
                media_id=media.id,
                origin_type="scalable_controls_save_as_new",
                origin_id=str(source_asset.id),
                idempotency_key=f"scalable-controls:{media.id}:new-asset",
            )
            committed = await session.get(AssetRevision, target_asset.current_revision_id)
            committed.note = note
            from project_service import attach_media_to_projects, live_project_ids_for_asset
            new_asset_project_ids = await live_project_ids_for_asset(session, source_asset.id)
            await attach_media_to_projects(session, new_asset_project_ids, media.id)
        else:
            committed = await commit_revision(
                session,
                asset_id=source_asset.id,
                media_id=media.id,
                parent_revision_id=source_revision.id,
                note=note,
                idempotency_key=f"scalable-controls:{media.id}:revision",
            )
            target_asset = source_asset

        provisional = list(await session.scalars(
            select(MediaOwner).where(
                MediaOwner.media_id == media.id,
                MediaOwner.root_kind == "upload",
                MediaOwner.root_id == str(media.id),
                MediaOwner.deleted_at.is_(None),
            )
        ))
        for owner in provisional:
            await session.delete(owner)
        await record_media_action(
            session, EDITED, media_id=media_id, asset_id=source_asset.id,
            detail={"result_media_id": media.id, "save_as_new": body.as_new_asset},
        )
        display_item = None
        if chat is not None:
            # The version shows in the transcript on the person's side, written
            # with the revision so neither lands without the other.
            display_item = ChatItem(
                chat_id=chat.id,
                item_type="media_display",
                media_id=media.id,
                media_ids=json.dumps([media.id]),
                asset_id=target_asset.id,
                asset_ids=json.dumps([target_asset.id]),
                show_role="final",
                item_metadata=json.dumps({"display_data": {
                    "title": None,
                    "status": "complete",
                    "rows": [{
                        "id": f"show_{uuid.uuid4().hex[:8]}",
                        "input": {"type": "output_only"},
                        "output": {
                            "status": "complete",
                            "media_id": media.id,
                            "file_format": media.file_format,
                            "asset_id": target_asset.id,
                        },
                    }],
                    "artifact": {
                        "asset_id": target_asset.id,
                        "revision_id": committed.id,
                        "revision_number": committed.revision_number,
                        "note": note,
                        "title": target_asset.title,
                        "by": "user",
                    },
                }}),
            )
            session.add(display_item)
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        log.error(f"Failed to save Scalable Image version: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save the new version") from exc

    result = ScalableRevisionResponse(
        asset_id=target_asset.id,
        revision_id=committed.id,
        media_id=media.id,
        revision_number=committed.revision_number,
        note=note,
    )

    if display_item is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": display_item.to_dict()})
        if target_asset.expires_at is not None:
            from utils.background_tasks import notify_asset_expiration_changed

            notify_asset_expiration_changed()
    await ws_manager.broadcast(
        "asset_created" if body.as_new_asset else "asset_current_revision_changed",
        {"asset_id": target_asset.id, "revision_id": committed.id, "media_id": media.id},
    )
    if body.as_new_asset:
        from project_service import broadcast_project_assets_changed
        for pid in new_asset_project_ids:
            await broadcast_project_assets_changed(
                pid, asset_ids=[target_asset.id], media_ids=[media.id], action="added",
            )
    return result


# ---------------------------------------------------------------------------
# Palette library
# ---------------------------------------------------------------------------


@router.get("/palettes/library")
async def palette_library(colors: Optional[int] = Query(None, ge=1, le=16)):
    """Palettes shipped by installed stimpacks, optionally only those of ``colors`` colors."""
    from palette_library import library_palettes

    palettes = await asyncio.to_thread(library_palettes, colors, get_current_profile())
    return {"palettes": palettes}

