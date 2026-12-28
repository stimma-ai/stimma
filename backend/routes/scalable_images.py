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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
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
    PrintEdits,
    ScalableSourceMissingInputError,
    attach_print_edits,
    attach_scalable_source,
    clean_named_palettes,
    doodla_props_to_input_specs,
    load_print_edits,
    load_scalable_source,
    matching_palette,
    merge_scalable_props,
    print_source_summary,
    read_pinned_font_snapshots,
    rebased_print_document,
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
            detail="This print is missing a required source asset or font and cannot be rendered.",
        )
    if loaded is None:
        raise HTTPException(status_code=400, detail="Not a print")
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
    return HTTPException(status_code=422, detail="Unable to draw this print with these settings.")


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
    # An edited print previews its base; the app replays the edits over it.
    print_media_id, _ = await _print_and_edits(session, media_id)
    loaded = await load_scalable_source_or_http(session, print_media_id, cached=True)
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


@dataclass
class _Rendered:
    """A print rendered with changed controls, not yet in the library."""

    png_bytes: bytes
    resp: dict[str, Any]
    render_ms: int
    pinned: dict[str, Any]
    sizing: dict[str, Any]
    font_snapshots: list[tuple[str, bytes]]


async def _render_with_controls(
    session: AsyncSession,
    *,
    print_item: MediaItem,
    loaded: LoadedScalableSource,
    overlay: dict[str, Any],
    error_media_id: int,
) -> _Rendered:
    """Render the print's program with ``overlay`` over its props, at its own size."""
    plain_ov, staged_ov, pinned_ov = await _resolve_prop_overrides(session, loaded, overlay)
    plain, staged, pinned = merge_scalable_props(loaded, plain_ov, staged_ov, pinned_ov)
    sizing = stored_render_sizing(loaded.bundle, print_item.width)
    try:
        font_snapshots = await read_pinned_font_snapshots(loaded)
    except ScalableSourceMissingInputError:
        raise HTTPException(
            status_code=422,
            detail="This print is missing a required source asset or font and cannot be rendered.",
        )
    try:
        png_bytes, resp, render_ms = await _render_png(
            _worker_request(loaded, plain, staged, overlay, mode="render", **sizing),
            DEFAULT_RENDER_TIMEOUT,
        )
    except ScalableImageWorkerError as exc:
        raise _worker_error_to_http(exc, error_media_id, "save")
    return _Rendered(
        png_bytes=png_bytes, resp=resp, render_ms=render_ms, pinned=pinned,
        sizing=sizing, font_snapshots=font_snapshots,
    )


async def _upload_png(png_bytes: bytes, source_item: MediaItem) -> int:
    """Upload a PNG as library media (provisionally owned) and return its id."""
    from upload_service import UploadError, UploadService

    stem = Path(source_item.original_filename or source_item.file_path or f"image-{source_item.id}").stem
    try:
        uploaded, _ = await UploadService().upload_file(png_bytes, f"{stem}.png", materialize_asset=False)
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return int(uploaded.id)


async def _record_print(
    session: AsyncSession,
    *,
    media: MediaItem,
    rendered: _Rendered,
    loaded: LoadedScalableSource,
    rerender_source_id: int,
    requested_palette: Optional[dict[str, Any]],
) -> None:
    """Provenance, lineage and the source bundle for a print rendered with changed controls."""
    from generation_metadata import build_parameters, dump_generation_metadata
    from utils.lineage import propagate_tool_lineage, record_lineage_from_inputs

    resp = rendered.resp
    bundle = loaded.bundle
    # Provenance and lineage, as a re-render from the agent records them.
    source_inputs: list[dict[str, Any]] = []
    for prop_name, ref in rendered.pinned.items():
        for mid in (ref if isinstance(ref, list) else [ref]):
            if mid is not None:
                source_inputs.append({"media_id": int(mid), "role": f"prop:{prop_name}"})
    source_inputs.append({"media_id": rerender_source_id, "role": "rerender_source"})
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

    new_props_schema = doodla_props_to_input_specs(resp.get("dd_props") or []) or (bundle.get("props_schema") or {})
    # A browsed palette, or the source's own when none is given, is kept
    # only while its colors are still the color props' values.
    if requested_palette is None:
        requested_palette = bundle.get("palette")
    palette = matching_palette(requested_palette, resp.get("resolved_props") or {}, new_props_schema)
    await attach_scalable_source(
        session,
        media=media,
        profile_id=get_current_profile(),
        program_source=str(bundle["program_source"]),
        filename=str(bundle.get("filename") or "program.py"),
        worker_result=resp,
        pinned_media=rendered.pinned,
        font_snapshots=rendered.font_snapshots,
        render_sizing=rendered.sizing,
        palettes=clean_named_palettes(bundle.get("palettes"), new_props_schema, strict=False),
        palette=palette,
        render_cost={"ms": rendered.render_ms, "width": int(resp["width"]), "height": int(resp["height"])},
    )


async def _drop_provisional_owner(session: AsyncSession, media_id: int) -> None:
    provisional = list(await session.scalars(
        select(MediaOwner).where(
            MediaOwner.media_id == media_id,
            MediaOwner.root_kind == "upload",
            MediaOwner.root_id == str(media_id),
            MediaOwner.deleted_at.is_(None),
        )
    ))
    for owner in provisional:
        await session.delete(owner)


async def _source_version(session: AsyncSession, media_id: int) -> tuple[MediaItem, AssetRevision, Asset]:
    """The media a control change starts from, and its revision and asset."""
    source_item = await _get_media_or_404(session, media_id)
    source_revision = await _revision_of(session, media_id)
    if source_revision is None:
        raise HTTPException(status_code=400, detail="This image is not a saved version of an asset")
    source_asset = await session.get(Asset, source_revision.asset_id)
    if source_asset is None or source_asset.deleted_at is not None or source_asset.state != "active":
        raise HTTPException(status_code=409, detail="The asset is unavailable")
    return source_item, source_revision, source_asset


async def _live_chat(session: AsyncSession, chat_id: Optional[int], *, fresh: bool = False) -> Optional[Chat]:
    if chat_id is None:
        return None
    chat = await session.get(Chat, chat_id, populate_existing=fresh)
    if chat is None or chat.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


@dataclass
class _Committed:
    target_asset: Any
    committed: Any
    note: str
    display_item: Any = None
    new_asset_project_ids: list[int] = field(default_factory=list)


async def _commit_version(
    session: AsyncSession,
    *,
    media: MediaItem,
    source_media_id: int,
    source_asset: Asset,
    source_revision: AssetRevision,
    note: str,
    as_new_asset: bool,
    chat: Optional[Chat],
    origin: str,
    origin_type: str,
    before_commit=None,
) -> _Committed:
    """Commit ``media`` as the next version of the asset (or a new asset) and commit the session.

    Takes the asset's writer lock, as save-edit does, only after the upload,
    then judges availability and "From version N" on fresh rows. Rolls back
    and raises on failure.
    """
    from asset_association_service import clear_asset_expiration
    from asset_service import commit_revision, create_asset_from_media
    from media_actions import EDITED, record_media_action

    try:
        from routes.media import _lock_editor_asset

        source_asset = await _lock_editor_asset(session, source_revision.asset_id)
        if source_asset is None or source_asset.deleted_at is not None or source_asset.state != "active":
            raise HTTPException(status_code=409, detail="The asset is unavailable")
        source_revision = await session.get(AssetRevision, source_revision.id, populate_existing=True)
        if source_revision is None or source_revision.deleted_at is not None:
            raise HTTPException(status_code=409, detail="This version is no longer available")
        if not as_new_asset and source_asset.current_revision_id != source_revision.id:
            note = f"From version {source_revision.revision_number} · {note}"
        if chat is not None:
            chat = await _live_chat(session, chat.id, fresh=True)

        if before_commit is not None:
            await before_commit(source_revision)

        await clear_asset_expiration(session, source_asset.id)
        new_asset_project_ids: list[int] = []
        if as_new_asset:
            target_asset = await create_asset_from_media(
                session,
                media_id=media.id,
                origin_type=origin_type,
                origin_id=str(source_asset.id),
                idempotency_key=f"{origin}:{media.id}:new-asset",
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
                idempotency_key=f"{origin}:{media.id}:revision",
            )
            target_asset = source_asset

        await _drop_provisional_owner(session, media.id)
        await record_media_action(
            session, EDITED, media_id=source_media_id, asset_id=source_asset.id,
            detail={"result_media_id": media.id, "save_as_new": as_new_asset},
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
            await session.flush()
            media.chat_item_id = display_item.id
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        log.error(f"Failed to save print version: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save the new version") from exc
    return _Committed(
        target_asset=target_asset,
        committed=committed,
        note=note,
        display_item=display_item,
        new_asset_project_ids=new_asset_project_ids,
    )


async def _announce_version(done: _Committed, *, media_id: int, as_new_asset: bool, chat_id: Optional[int]) -> ScalableRevisionResponse:
    target_asset, committed = done.target_asset, done.committed
    if done.display_item is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": done.display_item.to_dict()})
        if target_asset.expires_at is not None:
            from utils.background_tasks import notify_asset_expiration_changed

            notify_asset_expiration_changed()
    await ws_manager.broadcast(
        "asset_created" if as_new_asset else "asset_current_revision_changed",
        {"asset_id": target_asset.id, "revision_id": committed.id, "media_id": media_id},
    )
    if as_new_asset:
        from project_service import broadcast_project_assets_changed
        for pid in done.new_asset_project_ids:
            await broadcast_project_assets_changed(
                pid, asset_ids=[target_asset.id], media_ids=[media_id], action="added",
            )
    return ScalableRevisionResponse(
        asset_id=target_asset.id,
        revision_id=committed.id,
        media_id=media_id,
        revision_number=committed.revision_number,
        note=done.note,
    )


@router.post("/media/{media_id}/scalable-revision", response_model=ScalableRevisionResponse)
async def save_scalable_revision(
    media_id: int,
    body: ScalableRevisionRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Render changed controls at the version's own size and save a new revision or asset."""
    source_item, source_revision, source_asset = await _source_version(session, media_id)
    chat = await _live_chat(session, body.chat_id)

    loaded = await load_scalable_source_or_http(session, media_id, cached=True)
    rendered = await _render_with_controls(
        session, print_item=source_item, loaded=loaded, overlay=body.props or {}, error_media_id=media_id,
    )
    new_media_id = await _upload_png(rendered.png_bytes, source_item)
    note = (body.note or "").strip() or DEFAULT_SAVE_NOTE

    async def record(_revision: AssetRevision) -> None:
        media = await session.get(MediaItem, new_media_id)
        if media is None:
            raise RuntimeError(f"Media item {new_media_id} not found after upload")
        await _record_print(
            session,
            media=media,
            rendered=rendered,
            loaded=loaded,
            rerender_source_id=media_id,
            requested_palette=body.palette.model_dump() if body.palette is not None else None,
        )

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
        origin="scalable-controls",
        origin_type="scalable_controls_save_as_new",
        before_commit=record,
    )
    return await _announce_version(done, media_id=new_media_id, as_new_asset=body.as_new_asset, chat_id=body.chat_id)


# ---------------------------------------------------------------------------
# Edited prints: a new print base, and the editor's stack replayed over it
# ---------------------------------------------------------------------------


async def _print_and_edits(
    session: AsyncSession, media_id: int,
) -> tuple[int, Optional[PrintEdits]]:
    """The print whose program draws ``media_id``: itself, or an edited print's base."""
    edits = await load_print_edits(session, media_id, get_current_profile())
    return (edits.print_media_id if edits is not None else int(media_id)), edits


class PrintBaseRequest(BaseModel):
    props: dict[str, Any] = {}
    palette: Optional[BrowsedPalette] = None
    # The editor's stack document the new base is for; an edited print names its own.
    working_document_id: Optional[int] = None


class PrintBaseResponse(BaseModel):
    media_id: int
    file_hash: str
    width: int
    height: int


@router.post("/media/{media_id}/print-base", response_model=PrintBaseResponse)
async def render_print_base(
    media_id: int,
    body: PrintBaseRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Render a print (or an edited print's base) with changed controls, for a stack to sit on.

    The render is a print in its own right but not a version: the stack
    document it belongs to keeps it, and the edited version made from it pins it.
    """
    import image_stack_service as stack_service
    from asset_service import acquire_media_owner
    from database import WorkingDocument

    await _get_media_or_404(session, media_id)
    print_media_id, edits = await _print_and_edits(session, media_id)
    document_id = edits.working_document_id if edits is not None else body.working_document_id
    if document_id is None:
        raise HTTPException(status_code=400, detail="Name the edit document this print is for")
    document = await session.get(WorkingDocument, document_id)
    if document is None or document.deleted_at is not None or document.editor_type != stack_service.EDITOR_TYPE:
        raise HTTPException(status_code=404, detail="Stack document not found")

    print_item = await _get_media_or_404(session, print_media_id)
    loaded = await load_scalable_source_or_http(session, print_media_id, cached=True)
    rendered = await _render_with_controls(
        session, print_item=print_item, loaded=loaded, overlay=body.props or {}, error_media_id=media_id,
    )
    new_media_id = await _upload_png(rendered.png_bytes, print_item)
    try:
        media = await session.get(MediaItem, new_media_id)
        await _record_print(
            session,
            media=media,
            rendered=rendered,
            loaded=loaded,
            rerender_source_id=print_media_id,
            requested_palette=body.palette.model_dump() if body.palette is not None else None,
        )
        await acquire_media_owner(
            session,
            media_id=media.id,
            root_kind="working_document",
            root_id=str(document.id),
            role="print_base",
            idempotency_key=f"print-base:{document.id}:{media.id}",
        )
        await _drop_provisional_owner(session, media.id)
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        log.error(f"Failed to render print base: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to render the print") from exc
    return PrintBaseResponse(
        media_id=media.id, file_hash=media.file_hash, width=int(media.width or 0), height=int(media.height or 0),
    )


@router.get("/media/{media_id}/print-edits")
async def get_print_edits(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """An edited print's stack: the document and the print base it sits on."""
    await _get_media_or_404(session, media_id)
    edits = await load_print_edits(session, media_id, get_current_profile())
    if edits is None:
        raise HTTPException(status_code=404, detail="Not an edited print")
    return {
        "media_id": edits.media_id,
        "print_media_id": edits.print_media_id,
        "working_document_id": edits.working_document_id,
        "document": edits.document,
        "payloads": edits.payloads,
    }


async def _edited_print_media(
    session: AsyncSession,
    *,
    png_bytes: bytes,
    edits: PrintEdits,
    base: MediaItem,
    name_from: MediaItem,
) -> tuple[int, dict[str, Any]]:
    """Upload an edited print's replayed pixels; return the media id and its rebased document."""
    if await print_source_summary(session, base.id, get_current_profile()) is None:
        raise HTTPException(status_code=422, detail="The new base is not a print")
    return await _upload_png(png_bytes, name_from), rebased_print_document(edits.document, base)


async def record_edited_print(
    session: AsyncSession,
    *,
    media: MediaItem,
    base: MediaItem,
    document: dict[str, Any],
    working_document_id: int,
    payloads: dict[str, str],
) -> None:
    """Provenance, lineage and the edits record for an edited print's pixels."""
    from generation_metadata import dump_generation_metadata
    from routes.media import IMAGE_EDITOR_TOOL_ID
    from utils.lineage import propagate_tool_lineage, record_lineage

    await record_lineage(session=session, media_id=media.id, source_media_ids=[base.id], task_type="image-to-image")
    media.tool_id = IMAGE_EDITOR_TOOL_ID
    await propagate_tool_lineage(session, media.id, [base.id], own_tool_id=IMAGE_EDITOR_TOOL_ID)
    media.generation_metadata = dump_generation_metadata(
        task_type="image-to-image",
        source="stimma",
        tool_id=IMAGE_EDITOR_TOOL_ID,
        source_inputs=[{"media_id": base.id, "role": "source_image"}],
    )
    await attach_print_edits(
        session,
        media=media,
        profile_id=get_current_profile(),
        print_media_id=base.id,
        working_document_id=working_document_id,
        document=document,
        payloads=payloads,
    )


@router.post("/media/{media_id}/print-edit-revision", response_model=ScalableRevisionResponse)
async def save_edited_print_revision(
    media_id: int,
    file: UploadFile,
    base_media_id: int = Form(...),
    note: str = Form(""),
    chat_id: Optional[int] = Form(None),
    session: AsyncSession = Depends(get_db_session),
):
    """Save an edited print whose controls changed: the stack replayed over a new print base.

    ``file`` is the replay (made in the app, where the editor's compositor
    lives) and ``base_media_id`` the print render it was replayed over.
    """
    source_item, source_revision, source_asset = await _source_version(session, media_id)
    edits = await load_print_edits(session, media_id, get_current_profile())
    if edits is None:
        raise HTTPException(status_code=400, detail="Not an edited print")
    chat = await _live_chat(session, chat_id)
    base = await _get_media_or_404(session, base_media_id)
    new_media_id, document = await _edited_print_media(
        session, png_bytes=await file.read(), edits=edits, base=base, name_from=source_item,
    )

    async def record(_revision: AssetRevision) -> None:
        media = await session.get(MediaItem, new_media_id)
        if media is None:
            raise RuntimeError(f"Media item {new_media_id} not found after upload")
        await record_edited_print(
            session, media=media, base=base, document=document,
            working_document_id=edits.working_document_id, payloads=edits.payloads,
        )

    media = await session.get(MediaItem, new_media_id)
    done = await _commit_version(
        session,
        media=media,
        source_media_id=media_id,
        source_asset=source_asset,
        source_revision=source_revision,
        note=(note or "").strip() or DEFAULT_SAVE_NOTE,
        as_new_asset=False,
        chat=chat,
        origin="print-edits",
        origin_type="print_edits_save_as_new",
        before_commit=record,
    )
    return await _announce_version(done, media_id=new_media_id, as_new_asset=False, chat_id=chat_id)


class PrintReplayFailed(BaseModel):
    detail: str = ""


@router.post("/print-replay/{request_id}")
async def deliver_print_replay(request_id: str, file: UploadFile):
    """A window's replay of an edited print the server asked for. The first one wins."""
    import print_replay

    data = await file.read()
    if not data.startswith(b"\x89PNG"):
        raise HTTPException(status_code=422, detail="Expected a PNG")
    if not print_replay.deliver(request_id, data):
        raise HTTPException(status_code=409, detail="Nothing is waiting for this replay")
    return {"ok": True}


@router.post("/print-replay/{request_id}/failed")
async def fail_print_replay(request_id: str, body: PrintReplayFailed):
    """A window could not replay the edits; the request stops waiting."""
    import print_replay

    if not print_replay.fail(request_id, body.detail):
        raise HTTPException(status_code=409, detail="Nothing is waiting for this replay")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Palette library
# ---------------------------------------------------------------------------


@router.get("/palettes/library")
async def palette_library(colors: Optional[int] = Query(None, ge=1, le=16)):
    """Palettes shipped by installed stimpacks, optionally only those of ``colors`` colors."""
    from palette_library import library_palettes

    palettes = await asyncio.to_thread(library_palettes, colors, get_current_profile())
    return {"palettes": palettes}

