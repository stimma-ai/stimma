"""Durable finalization for chats after the short Undo grace period."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger
from database import (
    Asset,
    Chat,
    ChatItem,
    GenerationJob,
    LLMTrace,
    ManagedArtifact,
    MediaItem,
    MediaOwner,
)

log = get_logger(__name__)

CHAT_DELETE_GRACE_SECONDS = 5
FINALIZE_BATCH_SIZE = 50


@dataclass
class ChatFinalizationResult:
    finalized_chats: int = 0
    queued_media: int = 0


def _collect_chat_workspace_paths(
    chat_id: int,
    project_id: int | None,
    project_root_path: str | None = None,
    *,
    profile_id: str | None = None,
) -> list[Path]:
    """Return existing on-disk workspace directories belonging to ``chat_id``."""
    import app_dirs
    from agent.v2.workspace import get_chat_workspace_dir, get_legacy_chat_workspace_dir
    from project_service import get_project_root

    candidates: list[Path] = [
        # Non-project durable chat dir (<profile_dir>/chats/<chat_id>, containing workspace/)
        get_chat_workspace_dir(chat_id, profile_id=profile_id).parent,
        get_legacy_chat_workspace_dir(chat_id, profile_id=profile_id),
    ]
    if project_id is not None:
        # Compute without calling get_project_chat_workspace_dir(), which mkdir()s.
        candidates.append(
            get_project_root(project_id, profile_id=profile_id) / "chats" / str(chat_id)
        )
    if project_root_path:
        # Never treat a stale legacy unscoped <data_dir>/projects/<id> root_path as
        # belonging to this profile; its migrated location is already covered above.
        root_candidate = Path(project_root_path)
        legacy_unscoped_root = (
            app_dirs.get_data_dir() / "projects" / str(project_id)
            if project_id is not None
            else None
        )
        if (
            legacy_unscoped_root is None
            or root_candidate.resolve(strict=False)
            != legacy_unscoped_root.resolve(strict=False)
        ):
            candidates.append(root_candidate / "chats" / str(chat_id))

    existing: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen and (path.exists() or path.is_symlink()):
            seen.add(key)
            existing.append(path)
    return existing


def _extract_ephemeral_vision_paths(tool_results: list[str | None]) -> list[str]:
    """Return existing ephemeral agent-vision paths referenced by chat tool results."""
    from agent.v2.vision_payload import is_ephemeral_vision_path

    paths: list[str] = []
    seen: set[str] = set()
    for raw in tool_results:
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(parsed, dict) or not parsed.get("__view_image__"):
            continue
        path_str = parsed.get("path")
        if (
            isinstance(path_str, str)
            and path_str not in seen
            and is_ephemeral_vision_path(path_str)
            and Path(path_str).exists()
        ):
            seen.add(path_str)
            paths.append(path_str)
    return paths


async def _finalize_one_chat(
    session: AsyncSession,
    *,
    chat_id: int,
    cutoff: datetime,
    profile_id: str,
) -> int:
    """Purge one due chat and queue its newly unowned Media atomically."""
    chat = await session.scalar(
        select(Chat).where(
            Chat.id == chat_id,
            Chat.deleted_at.is_not(None),
            Chat.deleted_at <= cutoff,
        )
    )
    if chat is None:
        return 0

    chat_project_id = chat.project_id
    project_root_path: str | None = None
    if chat_project_id is not None:
        from database import Project

        project_root_path = await session.scalar(
            select(Project.root_path).where(Project.id == chat_project_id)
        )

    candidate_media_ids = set(
        await session.scalars(
            select(MediaOwner.media_id).where(
                MediaOwner.root_kind == "chat",
                MediaOwner.root_id == str(chat_id),
                MediaOwner.deleted_at.is_(None),
            )
        )
    )
    chat_jobs = list(
        await session.scalars(
            select(GenerationJob).where(
                GenerationJob.output_context_kind == "chat",
                GenerationJob.output_context_id == str(chat_id),
            )
        )
    )
    candidate_media_ids.update(
        job.result_media_id for job in chat_jobs if job.result_media_id is not None
    )
    chat_item_rows = list(
        (
            await session.execute(
                select(ChatItem.id, ChatItem.tool_result).where(ChatItem.chat_id == chat_id)
            )
        ).all()
    )
    chat_item_ids = [row[0] for row in chat_item_rows]
    ephemeral_vision_paths = _extract_ephemeral_vision_paths(
        [row[1] for row in chat_item_rows]
    )

    chat_artifacts = list(
        await session.scalars(
            select(ManagedArtifact).where(
                ManagedArtifact.owner_kind == "chat",
                ManagedArtifact.owner_id == str(chat_id),
                ManagedArtifact.deleted_at.is_(None),
            )
        )
    )
    existing_locators = {artifact.locator for artifact in chat_artifacts}
    for workspace_dir in _collect_chat_workspace_paths(
        chat_id,
        chat_project_id,
        project_root_path=project_root_path,
        profile_id=profile_id,
    ):
        locator = str(workspace_dir)
        if locator not in existing_locators:
            artifact = ManagedArtifact(
                owner_kind="chat",
                owner_id=str(chat_id),
                artifact_kind="chat_workspace",
                locator=locator,
                state="available",
            )
            session.add(artifact)
            chat_artifacts.append(artifact)
            existing_locators.add(locator)
    for vision_path in ephemeral_vision_paths:
        if vision_path not in existing_locators:
            artifact = ManagedArtifact(
                owner_kind="chat",
                owner_id=str(chat_id),
                artifact_kind="agent_vision_ephemeral",
                locator=vision_path,
                state="available",
            )
            session.add(artifact)
            chat_artifacts.append(artifact)
            existing_locators.add(vision_path)

    # Remove every strong edge held by the chat before deciding which Media is
    # collectible. Other roots (Assets, containers, other chats, editors) win.
    await session.execute(
        delete(MediaOwner).where(
            MediaOwner.root_kind == "chat",
            MediaOwner.root_id == str(chat_id),
        )
    )

    if chat_item_ids:
        await session.execute(
            update(MediaItem)
            .where(MediaItem.chat_item_id.in_(chat_item_ids))
            .values(chat_item_id=None)
        )
        await session.execute(
            update(Chat)
            .where(Chat.original_chatitem_id.in_(chat_item_ids))
            .values(original_chatitem_id=None)
        )

    # Delete any synced chat draft workspace documents (kv and blob) for this chat
    # and collect any blob digests that become orphaned so the delete operation
    # unlinks their files from workspace_blobs/.
    from sqlalchemy import func, or_
    from database import WorkspaceDoc
    import workspace_service

    draft_key = f"chat_{chat_id}_draft"
    draft_prefix = f"{draft_key}_"
    draft_filter = or_(
        WorkspaceDoc.key == draft_key,
        func.substr(WorkspaceDoc.key, 1, len(draft_prefix)) == draft_prefix,
    )
    draft_docs = list(
        await session.scalars(select(WorkspaceDoc).where(draft_filter))
    )
    candidate_blob_digests: set[str] = set()
    for doc in draft_docs:
        if doc.namespace == workspace_service.BLOB and doc.value:
            try:
                digest = workspace_service._blob_digest(json.loads(doc.value))
            except ValueError:
                digest = None
            if digest:
                candidate_blob_digests.add(digest)
    if draft_docs:
        await session.execute(delete(WorkspaceDoc).where(draft_filter))

    # LLM traces do not have ON DELETE CASCADE. Delete them explicitly, then
    # remove transcript rows and the chat identity under SQLite secure_delete.
    await session.execute(delete(LLMTrace).where(LLMTrace.chat_id == chat_id))
    await session.execute(
        delete(GenerationJob).where(
            GenerationJob.output_context_kind == "chat",
            GenerationJob.output_context_id == str(chat_id),
        )
    )
    await session.execute(
        update(Asset)
        .where(Asset.origin_type == "chat_final", Asset.origin_id == str(chat_id))
        .values(origin_id=None)
    )
    await session.execute(delete(ChatItem).where(ChatItem.chat_id == chat_id))
    await session.execute(delete(Chat).where(Chat.id == chat_id))
    await session.flush()

    if candidate_blob_digests:
        still_referenced: set[str] = set()
        for (value,) in (
            await session.execute(
                select(WorkspaceDoc.value).where(WorkspaceDoc.namespace == workspace_service.BLOB)
            )
        ).all():
            try:
                digest = workspace_service._blob_digest(json.loads(value)) if value else None
            except ValueError:
                digest = None
            if digest:
                still_referenced.add(digest)
        blob_root = workspace_service.blob_dir(profile_id)
        for digest in candidate_blob_digests - still_referenced:
            blob_path = blob_root / digest
            locator = str(blob_path)
            if locator not in existing_locators and blob_path.exists():
                artifact = ManagedArtifact(
                    owner_kind="chat",
                    owner_id=str(chat_id),
                    artifact_kind="workspace_blob",
                    locator=locator,
                    state="available",
                )
                session.add(artifact)
                chat_artifacts.append(artifact)
                existing_locators.add(locator)
        await session.flush()

    collectible = []
    if candidate_media_ids:
        for media in await session.scalars(
            select(MediaItem).where(
                MediaItem.id.in_(candidate_media_ids),
                MediaItem.deletion_pending_at.is_(None),
            )
        ):
            surviving_owner = await session.scalar(
                select(MediaOwner.id).where(
                    MediaOwner.media_id == media.id,
                    MediaOwner.deleted_at.is_(None),
                ).limit(1)
            )
            if surviving_owner is None:
                collectible.append(media)

    # Even a chat with no collectible Media gets a zero-item operation. The
    # deletion worker uses it to unlink chat workspaces and truncate historical
    # WAL frames before privacy deletion is considered complete.
    from delete_operations import create_delete_operation

    await create_delete_operation(
        session,
        profile_id=profile_id,
        kind="chat",
        media_items=collectible,
        managed_artifacts=chat_artifacts,
    )
    return len(collectible)


async def finalize_due_chat_deletions(
    session: AsyncSession,
    *,
    profile_id: str,
    now: datetime | None = None,
    grace_seconds: int = CHAT_DELETE_GRACE_SECONDS,
) -> ChatFinalizationResult:
    """Finalize due chat tombstones; failures remain retryable next worker pass."""
    cutoff = (now or datetime.utcnow()) - timedelta(seconds=grace_seconds)
    due_ids = list(
        await session.scalars(
            select(Chat.id)
            .where(Chat.deleted_at.is_not(None), Chat.deleted_at <= cutoff)
            .order_by(Chat.deleted_at, Chat.id)
            .limit(FINALIZE_BATCH_SIZE)
        )
    )
    result = ChatFinalizationResult()
    for chat_id in due_ids:
        try:
            queued = await _finalize_one_chat(
                session,
                chat_id=chat_id,
                cutoff=cutoff,
                profile_id=profile_id,
            )
        except Exception:
            await session.rollback()
            log.exception("Failed to finalize deleted chat", chat_id=chat_id)
            continue
        result.finalized_chats += 1
        result.queued_media += queued
    return result
