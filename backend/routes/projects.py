"""Project routes."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.dependencies import get_db_session
from database import (
    Asset,
    AssetRevision,
    Collection,
    CollectionSection,
    Chat,
    Flow,
    GenerationJob,
    MediaItem,
    Project,
    ProjectAsset,
    ProjectMedia,
    SavedView,
)
from models.api_models import (
    ProjectCreateRequest,
    ProjectResponse,
    ProjectSummaryResponse,
    ProjectUpdateRequest,
)
from llm_resolver import PROJECT_EFFORT_COLUMNS, PROJECT_ROLE_COLUMNS, normalize_model_slug
from memory_store import write_project_memory
from project_service import (
    broadcast_project_assets_changed,
    get_project_or_404,
    initialize_project_root,
)
from core.logging import get_logger
from utils.websocket import ws_manager

log = get_logger(__name__)

router = APIRouter(prefix="/api/projects", tags=["projects"])

# Per-role model override columns, in the order the settings UI shows them.
PROJECT_MODEL_COLUMNS = tuple(PROJECT_ROLE_COLUMNS.values())
# Effort overrides carry no slug normalization — they are level names.
PROJECT_EFFORT_COLS = tuple(PROJECT_EFFORT_COLUMNS.values())


async def _serialize_project(project: Project, session: AsyncSession) -> ProjectResponse:
    chat_count = await session.scalar(
        select(func.count()).select_from(Chat).where(
            Chat.project_id == project.id,
            Chat.deleted_at.is_(None),
            Chat.scope_kind.is_(None),  # scoped chats (the tool screen's assistant) aren't the user's chats
        )
    )
    collection_count = await session.scalar(
        select(func.count()).select_from(Collection).where(
            Collection.project_id == project.id,
            Collection.deleted_at.is_(None),
        )
    )
    asset_count = await session.scalar(
        select(func.count(MediaItem.id))
        .select_from(ProjectAsset)
        .join(Asset, Asset.id == ProjectAsset.asset_id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
        .where(
            ProjectAsset.project_id == project.id,
            ProjectAsset.deleted_at.is_(None),
            Asset.state == "active",
            Asset.deleted_at.is_(None),
            MediaItem.deleted_at.is_(None),
            or_(
                MediaItem.file_unavailable.is_(False),
                MediaItem.file_unavailable.is_(None),
            ),
        )
    )
    return ProjectResponse(
        **project.to_dict(),
        chat_count=chat_count or 0,
        collection_count=collection_count or 0,
        asset_count=asset_count or 0,
    )


@router.get("", response_model=list[ProjectSummaryResponse])
async def list_projects(session: AsyncSession = Depends(get_db_session)):
    # Independent correlated counts: joining chats, collections and assets in
    # one query multiplies their rows before COUNT(DISTINCT) can collapse them.
    chat_count = (
        select(func.count(Chat.id))
        .where(Chat.project_id == Project.id, Chat.deleted_at.is_(None), Chat.scope_kind.is_(None))
        .correlate(Project)
        .scalar_subquery()
    )
    collection_count = (
        select(func.count(Collection.id))
        .where(Collection.project_id == Project.id, Collection.deleted_at.is_(None))
        .correlate(Project)
        .scalar_subquery()
    )
    asset_count = (
        select(func.count(func.distinct(MediaItem.id)))
        .select_from(ProjectAsset)
        .join(Asset, Asset.id == ProjectAsset.asset_id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
        .where(
            ProjectAsset.project_id == Project.id,
            ProjectAsset.deleted_at.is_(None),
            Asset.state == "active",
            Asset.deleted_at.is_(None),
            MediaItem.deleted_at.is_(None),
            or_(
                MediaItem.file_unavailable.is_(False),
                MediaItem.file_unavailable.is_(None),
            ),
        )
        .correlate(Project)
        .scalar_subquery()
    )
    result = await session.execute(
        select(
            Project,
            chat_count.label("chat_count"),
            collection_count.label("collection_count"),
            asset_count.label("asset_count"),
        )
        .where(Project.deleted_at.is_(None))
        .order_by(Project.updated_at.desc(), Project.id.desc())
    )
    return [
        ProjectSummaryResponse(
            **project.to_dict(),
            chat_count=chat_count or 0,
            collection_count=collection_count or 0,
            asset_count=asset_count or 0,
        )
        for project, chat_count, collection_count, asset_count in result.all()
    ]


@router.post("", response_model=ProjectResponse)
async def create_project(
    request: ProjectCreateRequest,
    session: AsyncSession = Depends(get_db_session),
):
    project = Project(
        name=(request.name or "").strip(),
        **{
            column: normalize_model_slug(getattr(request, column))
            for column in PROJECT_MODEL_COLUMNS
        },
        **{column: getattr(request, column) for column in PROJECT_EFFORT_COLS},
    )
    session.add(project)
    await session.flush()
    await initialize_project_root(session, project)
    await session.commit()
    await session.refresh(project)

    from object_hash import salted_hash
    from telemetry import get_telemetry_client
    get_telemetry_client().track("project_created", {
        "projectHash": salted_hash(f"project:{project.id}"),
    }, category="organize")

    result = await _serialize_project(project, session)
    await ws_manager.broadcast("project_created", {"project": result.model_dump()})
    return result


@router.get("/activity")
async def get_project_activity(session: AsyncSession = Depends(get_db_session)):
    """Running jobs, chats and flows per project (project_id null = top level).

    Only entries with running work are listed. The same payload is pushed as
    the ``project_activity`` websocket event whenever work starts or stops.
    """
    from project_activity import compute_project_activity

    return {"activity": await compute_project_activity(session)}


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: int, session: AsyncSession = Depends(get_db_session)):
    project = await get_project_or_404(session, project_id)
    return await _serialize_project(project, session)


@router.put("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: int,
    request: ProjectUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
):
    project = await get_project_or_404(session, project_id)
    if request.name is not None:
        project.name = request.name.strip()
    if request.additional_instructions is not None:
        project.additional_instructions = request.additional_instructions
    if request.memory is not None:
        write_project_memory(project, request.memory)
    if request.agent_tool_config is not None:
        import json
        project.agent_tool_config = json.dumps(request.agent_tool_config)
    prev_fast = (
        project.quick_task_model_slug,
        project.tool_assistant_model_slug,
        project.quick_task_effort,
        project.tool_assistant_effort,
    )
    for column in PROJECT_MODEL_COLUMNS:
        value = getattr(request, column)
        if value is not None:
            # "" clears the override back to inheriting the profile setting.
            setattr(project, column, normalize_model_slug(value) if value else None)
    for column in PROJECT_EFFORT_COLS:
        value = getattr(request, column)
        if value is not None:
            setattr(project, column, value or None)
    next_fast = (
        project.quick_task_model_slug,
        project.tool_assistant_model_slug,
        project.quick_task_effort,
        project.tool_assistant_effort,
    )
    project.updated_at = datetime.utcnow()
    await session.commit()
    await session.refresh(project)
    if next_fast != prev_fast:
        from core.profile_context import get_current_profile
        from prompt_programs import session as fluent_session
        await fluent_session.end_all_sessions(
            profile_id=get_current_profile(),
            project_id=project_id,
            reason="project_settings_updated",
        )
    result = await _serialize_project(project, session)
    await ws_manager.broadcast("project_updated", {"project": result.model_dump()})
    return result


@router.delete("/{project_id}")
async def delete_project(project_id: int, session: AsyncSession = Depends(get_db_session)):
    project = await get_project_or_404(session, project_id)
    deleted_at = datetime.utcnow()

    chat_result = await session.execute(
        select(Chat.id).where(Chat.project_id == project_id, Chat.deleted_at.is_(None))
    )
    deleted_chat_ids = [row[0] for row in chat_result.all()]
    if deleted_chat_ids:
        from routes.chats import _cancel_chat_work, _end_chat_actors

        # Before anything is written: a running chat's Stop writes on its own connection.
        await _end_chat_actors(deleted_chat_ids)
        await session.execute(
            update(Chat)
            .where(Chat.id.in_(deleted_chat_ids))
            .values(deleted_at=deleted_at)
        )
        await _cancel_chat_work(session, deleted_chat_ids, deleted_at)

    collection_result = await session.execute(
        select(Collection.id).where(Collection.project_id == project_id, Collection.deleted_at.is_(None))
    )
    deleted_collection_ids = [row[0] for row in collection_result.all()]
    if deleted_collection_ids:
        await session.execute(
            update(Collection)
            .where(Collection.id.in_(deleted_collection_ids))
            .values(deleted_at=deleted_at, updated_at=deleted_at)
        )
        await session.execute(
            update(CollectionSection)
            .where(CollectionSection.collection_id.in_(deleted_collection_ids), CollectionSection.deleted_at.is_(None))
            .values(deleted_at=deleted_at, updated_at=deleted_at, is_default=False)
        )

    # Flows live in the project like chats and collections do.
    flow_result = await session.execute(
        select(Flow.id).where(Flow.project_id == project_id, Flow.deleted_at.is_(None))
    )
    deleted_flow_ids = [row[0] for row in flow_result.all()]
    if deleted_flow_ids:
        await session.execute(
            update(Flow)
            .where(Flow.id.in_(deleted_flow_ids))
            .values(deleted_at=deleted_at, updated_at=deleted_at, execution_state="idle")
        )

    # Assets are independent roots. Soft-delete organizational membership.
    await session.execute(
        update(ProjectAsset)
        .where(
            ProjectAsset.project_id == project_id,
            ProjectAsset.deleted_at.is_(None),
        )
        .values(deleted_at=deleted_at)
    )
    # Historical staging edges have no soft-delete column.
    await session.execute(
        delete(ProjectMedia).where(ProjectMedia.project_id == project_id)
    )

    await session.execute(update(SavedView).where(
        SavedView.project_id == project_id, SavedView.deleted_at.is_(None)
    ).values(deleted_at=deleted_at, updated_at=deleted_at))

    project.deleted_at = deleted_at
    project.updated_at = deleted_at
    await session.commit()
    if deleted_chat_ids:
        from routes.chats import _after_chats_deleted

        await _after_chats_deleted(deleted_chat_ids)

    await _cancel_project_jobs(session, project_id)
    if deleted_flow_ids:
        import flow_lifecycle

        for flow_id in deleted_flow_ids:
            try:
                await flow_lifecycle.stop_and_unregister(flow_id)
            except Exception as exc:  # noqa: BLE001 - deletion already committed
                log.warning(f"Stopping flow {flow_id} after project delete failed: {exc}")

    for flow_id in deleted_flow_ids:
        await ws_manager.broadcast("flow_deleted", {"flow_id": flow_id})
    for chat_id in deleted_chat_ids:
        await ws_manager.broadcast("chat_deleted", {"chat_id": chat_id})
    for collection_id in deleted_collection_ids:
        await ws_manager.broadcast("collection_deleted", {"collection_id": collection_id})
    await ws_manager.broadcast("project_deleted", {"project_id": project_id})

    from object_hash import salted_hash
    from telemetry import get_telemetry_client
    get_telemetry_client().track("project_deleted", {
        "projectHash": salted_hash(f"project:{project_id}"),
    }, category="organize")

    return {"status": "success"}


_ACTIVE_JOB_STATUSES = ("queued", "assigned", "processing")


async def _cancel_project_jobs(session: AsyncSession, project_id: int) -> None:
    """Stop queued and running tool jobs (single, batch, forever) of a deleted project."""
    from core.profile_context import get_current_profile

    job_ids = list(await session.scalars(
        select(GenerationJob.id).where(
            GenerationJob.project_id == project_id,
            GenerationJob.status.in_(_ACTIVE_JOB_STATUSES),
        )
    ))
    if not job_ids:
        return
    from generation_queue import get_generation_queue

    queue = get_generation_queue()
    profile_id = get_current_profile()
    for job_id in job_ids:
        try:
            await queue.cancel_job(
                job_id,
                profile_id=profile_id,
                error="Cancelled because the project was deleted",
            )
        except Exception as exc:  # noqa: BLE001 - fall back to marking it below
            log.warning(f"Cancelling job {job_id} after project delete failed: {exc}")
    # Anything the queue couldn't reach is still marked cancelled, so no
    # worker picks it up.
    await session.execute(
        update(GenerationJob)
        .where(
            GenerationJob.id.in_(job_ids),
            GenerationJob.status.in_(_ACTIVE_JOB_STATUSES),
        )
        .values(
            status="cancelled",
            error="Cancelled because the project was deleted",
            completed_at=datetime.utcnow(),
        )
    )
    await session.commit()


class _ProjectMediaRequest(BaseModel):
    media_ids: list[int]


@router.post("/{project_id}/assets")
async def add_media_to_project(
    project_id: int,
    request: _ProjectMediaRequest,
    session: AsyncSession = Depends(get_db_session),
):
    await get_project_or_404(session, project_id)
    result = await session.execute(
        select(MediaItem.id).where(
            MediaItem.id.in_(request.media_ids),
            MediaItem.deleted_at.is_(None),
        )
    )
    valid_ids = [row[0] for row in result.all()]
    from asset_association_service import asset_for_media, attach_asset_to_project

    added_asset_ids: list[int] = []
    added_media_ids: list[int] = []
    for media_id in valid_ids:
        asset = await asset_for_media(
            session,
            media_id,
            promote=True,
            origin_type="project_promotion",
        )
        if asset is None:
            continue
        await attach_asset_to_project(session, project_id, asset.id)
        added_asset_ids.append(asset.id)
        added_media_ids.append(media_id)
    await session.commit()
    await broadcast_project_assets_changed(
        project_id,
        asset_ids=added_asset_ids,
        media_ids=added_media_ids,
        action="added",
    )
    return {"status": "success", "added": len(added_asset_ids)}


@router.delete("/{project_id}/assets/{media_id}")
async def remove_project_media(
    project_id: int,
    media_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    await get_project_or_404(session, project_id)
    from asset_association_service import asset_for_media, detach_asset_from_project

    asset = await asset_for_media(session, media_id)
    removed = bool(
        asset
        and await detach_asset_from_project(session, project_id, asset.id)
    )
    await session.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="Asset not in project")
    await broadcast_project_assets_changed(
        project_id,
        asset_ids=[asset.id],
        media_ids=[media_id],
        action="removed",
    )
    return {"status": "success"}
