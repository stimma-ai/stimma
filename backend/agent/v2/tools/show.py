"""Display media to the user in chat."""

import asyncio
import json
import uuid
from hashlib import sha1
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from packages.manifest import is_package_format
from sqlalchemy.ext.asyncio import AsyncSession

from ..tools_registry import tool, ToolParameter

from core.logging import get_logger
from utils.workspace_copy import copy_workspace_file

log = get_logger(__name__)


@tool(
    name="show",
    description="Display media in chat. role='final' commits the media to the user's library as an Asset — use it only for results you produced for the user (generated, edited, composed). Everything shown just for viewing — work-in-progress, and reference material found or downloaded from elsewhere — is role='intermediate' and never becomes an Asset.",
    parameters=[
        ToolParameter(
            name="role",
            type="string",
            description="final only for results you produced for the user (commits an Asset to their library); intermediate for everything shown just for viewing — work-in-progress, downloaded/found reference material",
            enum=["intermediate", "final"],
            required=True,
        ),
        ToolParameter(
            name="media_id",
            type="integer",
            description="Media ID from library to display",
            required=False,
        ),
        ToolParameter(
            name="media_ids",
            type="array",
            description="Media IDs from the library to display together in one panel",
            required=False,
            items={"type": "integer"},
        ),
        ToolParameter(
            name="path",
            type="string",
            description="Path to a workspace file to display",
            required=False,
        ),
        ToolParameter(
            name="paths",
            type="array",
            description="Workspace file paths to display together in one panel",
            required=False,
            items={"type": "string"},
        ),
        ToolParameter(
            name="title",
            type="string",
            description="Optional title for the display",
            required=False,
        ),
        ToolParameter(
            name="revises",
            type="integer",
            description="Asset id of the artifact being revised — get it from the asset_id in an earlier show result or artifact: line. role must be 'final' and only one item may be shown. Commits this media as the next revision of that artifact so the user can step through versions, instead of a new library item.",
            required=False,
            scopes=frozenset({"agent"}),
        ),
        ToolParameter(
            name="artifact",
            type="boolean",
            description="Mark this as the first version of a single deliverable the user will iterate on, so the stage opens on it immediately instead of only appearing once you later call revises=. role must be 'final' and only one item may be shown; mutually exclusive with revises (which is for the follow-up iterations, not the first version).",
            required=False,
            scopes=frozenset({"agent"}),
        ),
        ToolParameter(
            name="revision_note",
            type="string",
            description="Short note describing what changed in this revision. Only meaningful with revises or artifact.",
            required=False,
            scopes=frozenset({"agent"}),
        ),
        ToolParameter(
            name="parent_revision",
            type="integer",
            description="Revision id to branch this revision from, if not the artifact's current revision (e.g. the user was viewing an older version). Only meaningful with revises.",
            required=False,
            scopes=frozenset({"agent"}),
        ),
    ],
    scope="both",
)
async def show(
    role: str,
    media_id: int | None = None,
    media_ids: list[int] | None = None,
    path: str | None = None,
    paths: list[str] | None = None,
    title: str | None = None,
    revises: int | None = None,
    artifact: bool = False,
    revision_note: str | None = None,
    parent_revision: int | None = None,
    **kwargs,
) -> str:
    from utils.websocket import ws_manager

    session: AsyncSession = kwargs.get("session")
    chat_id: int = kwargs.get("chat_id")

    if not session:
        return "Error: No database session available"
    if role not in {"intermediate", "final"}:
        return "Error: role must be 'intermediate' or 'final'"
    normalized_media_ids = _normalize_media_ids(media_id, media_ids)
    normalized_paths = _normalize_paths(path, paths)

    if not normalized_media_ids and not normalized_paths:
        return "Error: Provide media_id/media_ids and/or path/paths"

    if revises is not None and artifact:
        return "Error: revises and artifact are mutually exclusive"
    if revision_note and revises is None and not artifact:
        return "Error: revision_note requires revises=<existing asset_id> or artifact=True for a first version. To update a package, use the asset_id from its earlier show result."
    if revises is not None:
        if kwargs.get("_tool_scope") == "flow":
            return "Error: revises is not available in flow chats"
        if len(normalized_media_ids) + len(normalized_paths) != 1:
            return "Error: revises requires exactly one media_id or path"
        if role != "final":
            return "Error: revises requires role='final'"
    elif artifact:
        if kwargs.get("_tool_scope") == "flow":
            return "Error: artifact is not available in flow chats"
        if len(normalized_media_ids) + len(normalized_paths) != 1:
            return "Error: artifact requires exactly one media_id or path"
        if role != "final":
            return "Error: artifact requires role='final'"

    # Guard: skip media_ids that were already displayed this turn
    shown: set[int] | None = kwargs.get("_shown_media_ids")
    if role == "intermediate" and shown is not None and normalized_media_ids and not normalized_paths:
        new_ids = [mid for mid in normalized_media_ids if mid not in shown]
        if not new_ids:
            return "These items were already displayed to the user."
        normalized_media_ids = new_ids

    workspace_dir = kwargs.get("workspace_dir")
    rows: list[dict[str, Any]] = []

    # Auto-save workspace paths to library so shown media is always persisted
    source_notes: list[str] = []
    for item_path in normalized_paths:
        if session and workspace_dir:
            from ..file_sources import unrecorded_note

            shown_file = Path(item_path) if Path(item_path).is_absolute() else Path(workspace_dir) / item_path
            if note := await unrecorded_note(session, workspace_dir, shown_file):
                source_notes.append(note)
        saved_id = await _auto_save_path(
            item_path, workspace_dir, session, chat_id,
            project_workspace_dir=kwargs.get("project_workspace_dir"),
        )
        if saved_id is not None:
            normalized_media_ids.append(saved_id)
        else:
            # Fallback: display from workspace URL if save fails
            row_or_error = await _build_path_row(item_path, chat_id, workspace_dir)
            if isinstance(row_or_error, str):
                return row_or_error
            rows.append(row_or_error)

    # Look up file_format for each media item (needed for composite types like grids/sets)
    from database import MediaItem
    from sqlalchemy import select
    format_map: dict[int, str] = {}
    if normalized_media_ids:
        result = await session.execute(
            select(MediaItem.id, MediaItem.file_format)
            .where(MediaItem.id.in_(normalized_media_ids))
        )
        format_map = {row.id: row.file_format for row in result.all()}

    for item_media_id in normalized_media_ids:
        output: dict[str, Any] = {"status": "complete", "media_id": item_media_id}
        if item_media_id in format_map:
            output["file_format"] = format_map[item_media_id]
        rows.append({
            "id": f"show_{uuid.uuid4().hex[:8]}",
            "input": {"type": "output_only"},
            "output": output,
        })

    # Track what we displayed so duplicate show calls become no-ops
    if shown is not None:
        shown.update(normalized_media_ids)

    artifact_info: dict[str, Any] | None = None
    if revises is not None and normalized_media_ids:
        revise_media_id = normalized_media_ids[0]
        if format_map.get(revise_media_id) in {"stimmaset.json", "stimmagrid.json"}:
            return "Error: revises does not support sets or grids"
        revision_or_error = await _commit_show_artifact(
            session=session,
            chat_id=chat_id,
            media_id=revise_media_id,
            revises=revises,
            revision_note=revision_note,
            parent_revision=parent_revision,
        )
        if isinstance(revision_or_error, str):
            return revision_or_error
        revision = revision_or_error
        from database import Asset

        asset = await session.get(Asset, revision.asset_id)
        asset_ids = [revision.asset_id]
        artifact_info = {
            "asset_id": revision.asset_id,
            "revision_id": revision.id,
            "revision_number": revision.revision_number,
            "note": revision.note,
            "title": asset.title if asset else None,
        }
    else:
        # A package is an artifact whether or not the caller said so: it is a
        # deliverable with revisions, and it belongs on the stage rather than in
        # the image viewer. Making it implicit means no caller has to remember.
        if normalized_media_ids and (
            is_package_format(format_map.get(normalized_media_ids[0]))
            or format_map.get(normalized_media_ids[0]) == "stimmasheet.html"
        ):
            artifact = True
        if artifact and normalized_media_ids:
            artifact_media_id = normalized_media_ids[0]
            if format_map.get(artifact_media_id) in {"stimmaset.json", "stimmagrid.json"}:
                return "Error: artifact does not support sets or grids"
        asset_ids = await _apply_show_disposition(
            session=session,
            chat_id=chat_id,
            media_ids=normalized_media_ids,
            role=role,
        )
        if artifact and normalized_media_ids and asset_ids and asset_ids[0] is not None:
            from database import Asset, AssetRevision, MediaItem
            from productions.bundle import given_title

            asset = await session.get(Asset, asset_ids[0])
            current_revision = (
                await session.get(AssetRevision, asset.current_revision_id)
                if asset and asset.current_revision_id
                else None
            )
            if current_revision is not None:
                # The display title is the artifact's natural name; the plain
                # disposition path leaves Asset.title empty.
                named = title or given_title(await session.get(MediaItem, current_revision.primary_media_id))
                if asset is not None and not asset.title and named:
                    asset.title = named
                    await session.flush()
                artifact_info = {
                    "asset_id": asset.id,
                    "revision_id": current_revision.id,
                    "revision_number": current_revision.revision_number,
                    "note": revision_note,
                    "title": asset.title,
                }
    asset_by_media = dict(zip(normalized_media_ids, asset_ids))
    for row in rows:
        row_media_id = row.get("output", {}).get("media_id")
        asset_id = asset_by_media.get(row_media_id)
        if asset_id is not None:
            row["output"]["asset_id"] = asset_id

    result = await _create_display_item(
        session=session,
        chat_id=chat_id,
        rows=rows,
        title=title,
        role=role,
        media_ids=normalized_media_ids,
        asset_ids=[asset_id for asset_id in asset_ids if asset_id is not None],
        ws_manager=ws_manager,
        artifact_info=artifact_info,
        asset_by_media=asset_by_media,
        artifact_is_new_asset=bool(artifact),
        append_to=None if artifact_info else kwargs.get("_append_to_item"),
        created=kwargs.get("_created_item"),
    )
    if artifact_info:
        result = (
            f"{result}\n"
            f"artifact: asset_id={artifact_info['asset_id']} "
            f"revision=v{artifact_info['revision_number']} "
            f"revision_id={artifact_info['revision_id']}"
        )
    if role == "final" and chat_id is not None and normalized_media_ids and not any(
        format_map.get(mid) == "stimmasheet.html" for mid in normalized_media_ids
    ):
        from contact_sheet import latest_sheet_for_chat

        sheet = await latest_sheet_for_chat(session, chat_id)
        if sheet is not None:
            result += (
                f"\nThis chat has a contact sheet (asset_id={sheet.id}). If these belong with that work, "
                "add them to it with stimma.contact_sheets.open() and publish() so the user finds them there."
            )
    return "\n".join([result, *source_notes])


async def _commit_show_artifact(
    *,
    session: AsyncSession,
    chat_id: int | None,
    media_id: int,
    revises: int,
    revision_note: str | None,
    parent_revision: int | None,
):
    """Commit media_id as the next revision of the `revises` artifact.

    Returns the new AssetRevision on success, or a facts-only error string.
    """
    from datetime import datetime

    from asset_association_service import mirror_media_associations_to_asset
    from asset_service import AssetServiceError, commit_artifact_revision
    from database import MediaOwner

    try:
        async with session.begin_nested():
            revision = await commit_artifact_revision(
                session,
                media_id=media_id,
                revises=revises,
                note=revision_note,
                parent_revision_id=parent_revision,
            )
            # A sprite revision is a container revision: pin the document's
            # referenced artifacts as exact members so they are retained and the
            # content endpoint reports this revision's members, not a hash guess.
            from database import Asset, MediaItem
            from sprite_document import is_sprite_format

            media = await session.get(MediaItem, media_id)
            container_kind = None
            if media is not None and is_sprite_format(media.file_format):
                container_kind = "sprite"
            elif media is not None and is_package_format(media.file_format):
                container_kind = "package"
            elif media is not None and media.file_format == "stimmasheet.html":
                container_kind = "sheet"
            if container_kind is not None:
                from container_service import (
                    infer_structured_member_specs,
                    populate_container_revision_members,
                )

                asset = await session.get(Asset, revision.asset_id)
                if asset is None or asset.asset_type != container_kind:
                    raise AssetServiceError(f"revises must name a {container_kind} asset when showing a {container_kind}")
                await populate_container_revision_members(
                    session,
                    container_asset_id=revision.asset_id,
                    revision_id=revision.id,
                    members=await infer_structured_member_specs(session, container_media=media),
                )
            await mirror_media_associations_to_asset(session, media_id=media_id, asset_id=revision.asset_id)
            owners = list(
                await session.scalars(
                    select(MediaOwner).where(
                        MediaOwner.media_id == media_id,
                        MediaOwner.root_kind == "chat",
                        MediaOwner.root_id == str(chat_id),
                        MediaOwner.deleted_at.is_(None),
                    )
                )
            )
            now = datetime.utcnow()
            for owner in owners:
                owner.deleted_at = now
            await session.flush()
            return revision
    except AssetServiceError as e:
        return f"Error: Could not commit revision: {e}"


async def _apply_show_disposition(
    *,
    session: AsyncSession,
    chat_id: int,
    media_ids: list[int],
    role: str,
) -> list[int | None]:
    """Retain intermediates or atomically promote finals for this chat."""
    from datetime import datetime

    from asset_association_service import mirror_media_associations_to_asset
    from asset_service import acquire_media_owner, create_asset_from_media
    from database import AssetRevision, GenerationJob, MediaItem, MediaOwner

    results: list[int | None] = []
    for media_id in media_ids:
        media = await session.get(MediaItem, media_id)
        if media is None or media.deleted_at is not None:
            results.append(None)
            continue
        existing_revision = await session.scalar(
            select(AssetRevision).where(
                AssetRevision.primary_media_id == media_id,
                AssetRevision.deleted_at.is_(None),
            )
        )
        if role == "intermediate":
            if existing_revision is None:
                await acquire_media_owner(
                    session,
                    media_id=media_id,
                    root_kind="chat",
                    root_id=chat_id,
                    role="intermediate",
                    idempotency_key=f"chat:{chat_id}:media:{media_id}:intermediate",
                )
            results.append(existing_revision.asset_id if existing_revision else None)
            continue

        expires_at = None
        generation_job = await session.scalar(
            select(GenerationJob)
            .where(
                GenerationJob.result_media_id == media_id,
                GenerationJob.status == "completed",
            )
            .order_by(GenerationJob.id.desc())
            .limit(1)
        )
        if (
            existing_revision is None
            and generation_job is not None
            and generation_job.auto_delete_duration
            and generation_job.completed_at is not None
        ):
            from generation_queue import parse_duration

            duration = parse_duration(generation_job.auto_delete_duration)
            if duration is not None:
                expires_at = generation_job.completed_at + duration

        embedded_media_ids: list[int] = []
        from sprite_document import container_type_for_format

        container_type = container_type_for_format(media.file_format)
        if container_type is not None:
            from container_service import (
                create_container_asset_from_media,
                infer_structured_member_specs,
            )
            member_specs = await infer_structured_member_specs(
                session, container_media=media
            )
            embedded_media_ids = [
                int(spec["embedded_media_id"])
                for spec in member_specs
                if spec.get("embedded_media_id") is not None
            ]
            asset = await create_container_asset_from_media(
                session,
                media_id=media_id,
                container_type=container_type,
                members=member_specs,
                origin_type="chat_final",
                origin_id=str(chat_id),
                idempotency_key=f"chat:{chat_id}:media:{media_id}:final",
            )
            asset.expires_at = expires_at
        else:
            asset = await create_asset_from_media(
                session,
                media_id=media_id,
                origin_type="chat_final",
                origin_id=str(chat_id),
                idempotency_key=f"chat:{chat_id}:media:{media_id}:final",
                expires_at=expires_at,
            )
        await mirror_media_associations_to_asset(
            session, media_id=media_id, asset_id=asset.id
        )
        # The AssetRevision is now the strong root. Release every provisional
        # ownership edge held by this chat for the exact Media.
        owners = list(
            await session.scalars(
                select(MediaOwner).where(
                    MediaOwner.media_id.in_([media_id, *embedded_media_ids]),
                    MediaOwner.root_kind == "chat",
                    MediaOwner.root_id == str(chat_id),
                    MediaOwner.deleted_at.is_(None),
                )
            )
        )
        now = datetime.utcnow()
        for owner in owners:
            owner.deleted_at = now
        results.append(asset.id)
    await session.flush()
    return results


def _normalize_media_ids(media_id: int | None, media_ids: list[int] | None) -> list[int]:
    values: list[int] = []
    if media_id is not None:
        values.append(media_id)
    for value in media_ids or []:
        if isinstance(value, int):
            values.append(value)
    return values


def _normalize_paths(path: str | None, paths: list[str] | None) -> list[str]:
    values: list[str] = []
    if path:
        values.append(path)
    for value in paths or []:
        if isinstance(value, str) and value:
            values.append(value)
    return values


async def _build_path_row(path: str, chat_id: int, workspace_dir: str | None) -> dict[str, Any] | str:
    resolved = Path(path)
    if not resolved.is_absolute() and workspace_dir:
        resolved = Path(workspace_dir) / path

    if not resolved.exists():
        return f"Error: File not found: {resolved}"

    filename = resolved.name
    if workspace_dir:
        staged = _stage_for_workspace_url(resolved, Path(workspace_dir))
        if isinstance(staged, str):
            return staged
        filename = staged.name
    workspace_url = f"/api/chats/{chat_id}/workspace/{filename}"

    return {
        "id": f"show_{uuid.uuid4().hex[:8]}",
        "input": {"type": "output_only"},
        "output": {"status": "complete", "workspace_url": workspace_url},
    }


def _stage_for_workspace_url(resolved: Path, workspace_dir: Path) -> Path | str:
    workspace_root = workspace_dir.resolve()
    source = resolved.resolve()

    # Route only supports /workspace/{filename}, so stage anything not already
    # in the workspace root into the root with a collision-safe name.
    if source.parent == workspace_root:
        return source

    target_name = source.name
    target = workspace_root / target_name
    if target.exists():
        try:
            if source.samefile(target):
                return target
        except OSError:
            pass
        digest = sha1(str(source).encode("utf-8")).hexdigest()[:8]
        target = workspace_root / f"{source.stem}_{digest}{source.suffix}"

    try:
        copy_workspace_file(source, target)
    except Exception as e:
        log.warning(f"Failed to stage file for show(): {e}")
        return f"Error: Could not prepare file for display: {e}"

    return target


async def _auto_save_path(
    path: str,
    workspace_dir: str | None,
    session: AsyncSession,
    chat_id: int | None = None,
    project_workspace_dir: str | None = None,
) -> int | None:
    """Save a shown workspace file to the library, with the sources recorded
    for it. A file whose bytes already are a library item is that item.
    Returns media_id on success, None on failure."""
    from .library import save_workspace_file

    try:
        from ..file_sources import library_item_for_file

        project_id = None
        if chat_id and session:
            from database import Chat
            chat = await session.get(Chat, chat_id)
            project_id = chat.project_id if chat is not None else None

        full = Path(path) if Path(path).is_absolute() else Path(workspace_dir or ".") / path
        if session:
            existing = await library_item_for_file(session, full, project_id)
            if existing is not None:
                return existing

        raw = await save_workspace_file(
            session=session,
            path=path,
            workspace_dir=Path(workspace_dir) if workspace_dir else None,
            save_tags=None,
            chat_id=chat_id,
            project_id=project_id,
        )
        if isinstance(raw, str) and not raw.startswith("Error:"):
            return json.loads(raw)["media_id"]
    except Exception as e:
        log.warning(f"[show] Auto-save failed for {path}: {e}")
    return None


async def _create_display_item(
    session, chat_id, rows, title, role, media_ids, asset_ids, ws_manager,
    artifact_info=None, asset_by_media=None, artifact_is_new_asset=False,
    append_to=None, created=None,
):
    from database import ChatItem

    # A run that shows results under one title as they finish grows one card
    # (append_to: that card's id) rather than stacking a card per batch.
    existing = await session.get(ChatItem, append_to) if append_to is not None else None
    if (existing is not None and existing.chat_id == chat_id
            and existing.item_type == "media_display" and existing.show_role == role):
        try:
            old_data = json.loads(existing.item_metadata or "{}").get("display_data") or {}
        except (TypeError, ValueError):
            old_data = {}
        merged_rows = list(old_data.get("rows") or []) + rows
        merged_media = list(json.loads(existing.media_ids) if existing.media_ids else
                            ([existing.media_id] if existing.media_id else [])) + list(media_ids)
        merged_assets = list(json.loads(existing.asset_ids) if existing.asset_ids else
                             ([existing.asset_id] if existing.asset_id else [])) + list(asset_ids)
        display_data = {**old_data, "title": title or old_data.get("title"), "rows": merged_rows}
        existing.media_id = merged_media[0] if len(merged_media) == 1 else None
        existing.media_ids = json.dumps(merged_media) if merged_media else None
        existing.asset_id = merged_assets[0] if len(merged_assets) == 1 else None
        existing.asset_ids = json.dumps(merged_assets) if merged_assets else None
        existing.item_metadata = json.dumps({"display_data": display_data})
        await session.commit()
        display_item = existing
        item_event = "chat_item_updated"
    else:
        display_title = title or (f"Showing {len(rows)} items" if len(rows) > 1 else None)
        display_data = {
            "title": display_title,
            "status": "complete",
            "rows": rows,
        }
        if artifact_info:
            display_data["artifact"] = artifact_info

        display_item = ChatItem(
            chat_id=chat_id,
            item_type="media_display",
            media_id=media_ids[0] if len(media_ids) == 1 else None,
            media_ids=json.dumps(media_ids) if media_ids else None,
            asset_id=asset_ids[0] if len(asset_ids) == 1 else None,
            asset_ids=json.dumps(asset_ids) if asset_ids else None,
            show_role=role,
            item_metadata=json.dumps({"display_data": display_data}),
        )
        session.add(display_item)
        if media_ids:
            # What the agent put together itself has no job to say which chat made it.
            from database import MediaItem

            await session.flush()
            await session.execute(update(MediaItem).where(
                MediaItem.id.in_(media_ids), MediaItem.chat_item_id.is_(None),
            ).values(chat_item_id=display_item.id))
        await session.commit()
        item_event = "chat_item_created"
    if created is not None and not artifact_info:
        created["id"] = display_item.id
    if asset_ids:
        from database import Asset

        has_expiration = await session.scalar(
            select(Asset.id).where(
                Asset.id.in_(asset_ids),
                Asset.expires_at.is_not(None),
                Asset.state == "active",
                Asset.deleted_at.is_(None),
            ).limit(1)
        )
        if has_expiration is not None:
            from utils.background_tasks import notify_asset_expiration_changed

            notify_asset_expiration_changed()

    await ws_manager.broadcast(item_event, {
        "chat_id": chat_id,
        "item": display_item.to_dict(),
    })
    if role == "final" and artifact_info and not artifact_is_new_asset:
        await ws_manager.broadcast("asset_current_revision_changed", {
            "asset_id": artifact_info["asset_id"],
            "revision_id": artifact_info["revision_id"],
        })
    elif role == "final":
        for index, asset_id in enumerate(asset_ids):
            await ws_manager.broadcast("asset_created", {
                "asset_id": asset_id,
                "media_id": media_ids[index] if index < len(media_ids) else None,
            })

    base = "Displayed 1 item to user." if len(rows) == 1 else f"Displayed {len(rows)} items to user."
    # Report every media_id shown, including ones just saved from a workspace
    # path: the transcript never replays the display itself, so this result is
    # the agent's only record of what the user is looking at.
    asset_by_media = asset_by_media or {}
    if not media_ids:
        return base
    # role='final' always creates an Asset — report its id alongside so a
    # follow-up show(revises=...) call has an unambiguous handle instead of a
    # media_id that might collide with an unrelated asset's id.
    return base + " " + ", ".join(
        f"media_id={mid} asset_id={asset_by_media[mid]}" if asset_by_media.get(mid) is not None
        else f"media_id={mid}"
        for mid in media_ids
    )
