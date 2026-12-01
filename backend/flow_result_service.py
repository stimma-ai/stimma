"""Ownership and Asset finalization for persistent Flow media results."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Callable

from delete_operations import queue_released_media

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from asset_association_service import (
    attach_asset_to_project,
    mirror_media_associations_to_asset,
)
from asset_service import (
    AssetServiceError,
    acquire_media_owner,
    create_asset_from_media,
)
from sprite_document import container_type_for_format
from container_service import (
    create_container_asset_from_media,
    infer_structured_member_specs,
)
from database import Flow, MediaItem, MediaOwner
from flow_runtime.paths import get_flow_state_db_path


VALID_FLOW_OUTPUT_DISPOSITIONS = frozenset(
    {"independent", "container", "internal", "ephemeral"}
)


async def finalize_flow_media_result(
    session: AsyncSession,
    *,
    flow_id: int,
    equation_key: str,
    media_ids: list[int],
    disposition: str,
    project_id: int | None = None,
    publish: Callable[[], None] | None = None,
) -> list[int]:
    """Retain equation Media and promote only declared durable outputs.

    Replace the equation's prior ownership set with this result. Surfaced
    independent/container outputs transfer to AssetRevision ownership; internal
    results remain contextual Media and never enter Asset browsers. Ephemeral
    results are retained only until the equation is replaced or the run ends.
    """
    if disposition not in VALID_FLOW_OUTPUT_DISPOSITIONS:
        raise AssetServiceError(f"Invalid Flow output disposition: {disposition}")

    root_id = f"{flow_id}:{equation_key}"
    ordered_ids = list(dict.fromkeys(int(media_id) for media_id in media_ids))
    promotion = publish is not None and disposition in {"independent", "container"}
    role = (
        f"pending_{disposition}"
        if promotion
        else ("ephemeral" if disposition == "ephemeral" else "result")
    )
    media_items: list[MediaItem] = []
    for media_id in ordered_ids:
        media = await session.get(MediaItem, media_id)
        if media is None or media.deleted_at is not None:
            raise AssetServiceError(f"Flow result Media {media_id} is unavailable")
        media_items.append(media)
        await acquire_media_owner(
            session,
            media_id=media_id,
            root_kind="flow_equation",
            root_id=root_id,
            role=role,
            idempotency_key=f"flow:{root_id}:media:{media_id}"
            + (f":{role}" if promotion else ""),
        )

    equation_owners = (
        (MediaOwner.root_kind == "flow_equation"),
        (MediaOwner.root_id == root_id),
    )
    contextual = disposition in {"internal", "ephemeral"}
    if disposition == "container" and ordered_ids and len(ordered_ids) != 1:
        raise AssetServiceError("Container Flow output requires exactly one Media item")

    if not ordered_ids and not await session.scalar(
        select(MediaOwner.id)
        .where(*equation_owners, MediaOwner.deleted_at.is_(None))
        .limit(1)
    ):
        if publish is not None:
            publish()
        return []

    async def finish():
        asset_ids: list[int] = []
        surfaced = media_items if not contextual else []
        for media in surfaced:
            container_type = container_type_for_format(media.file_format)
            if container_type is not None:
                members = await infer_structured_member_specs(
                    session, container_media=media
                )
                asset = await create_container_asset_from_media(
                    session,
                    media_id=media.id,
                    container_type=container_type,
                    members=members,
                    origin_type="flow_output",
                    origin_id=root_id,
                    idempotency_key=f"flow:{root_id}:media:{media.id}:asset",
                )
            elif disposition == "container":
                raise AssetServiceError("Container Flow output must be a set or grid")
            else:
                asset = await create_asset_from_media(
                    session,
                    media_id=media.id,
                    origin_type="flow_output",
                    origin_id=root_id,
                    idempotency_key=f"flow:{root_id}:media:{media.id}:asset",
                )
            await mirror_media_associations_to_asset(
                session, media_id=media.id, asset_id=asset.id
            )
            if project_id is not None:
                await attach_asset_to_project(session, project_id, asset.id)
            asset_ids.append(asset.id)

        if surfaced:
            # Promotion transfers the new payload to an Asset in this transaction.
            # A crash before publication must not leave an extra equation owner.
            await _release(
                session, *equation_owners, MediaOwner.media_id.in_(ordered_ids)
            )
        await _release(
            session, *equation_owners, MediaOwner.media_id.not_in(ordered_ids)
        )
        return asset_ids

    if publish is None:
        return await finish()

    # Commit only contextual protection first. Stage promotion and releases
    # together, then publish synchronously while this transaction holds the
    # profile writer. Rejecting a superseded attempt rolls back both changes.
    await session.commit()
    async with session.begin():
        asset_ids = await finish()
        publish()
    return asset_ids


async def _release(session, *conditions):
    rows = (
        await session.execute(
            update(MediaOwner)
            .where(MediaOwner.deleted_at.is_(None), *conditions)
            .values(deleted_at=datetime.utcnow())
            .returning(MediaOwner.media_id, MediaOwner.root_id, MediaOwner.role)
        )
    ).all()
    ids = [row.media_id for row in rows]
    if rows:
        await _retain_copied_results(session, rows)
    await queue_released_media(session, ids)
    return ids


async def _retain_copied_results(session, released):
    # Forks copy the parent's state.db. Older forks have no ledger entry for
    # inherited results. Materialize their edges while the releasing writer
    # still holds the profile lock, including forks that can be restored.
    flow_id = int(released[0].root_id.partition(":")[0])
    async for child_id in _descendants(session, flow_id):
        await _retain_matching_results(session, child_id, released)


async def _descendants(session, flow_id):
    parents = {flow_id}
    visited = set(parents)
    while parents:
        children = set(
            await session.scalars(select(Flow.id).where(Flow.parent_id.in_(parents)))
        )
        parents = children - visited
        visited.update(parents)
        for child_id in parents:
            yield child_id


async def _retain_matching_results(session, child_id, released):
    path = get_flow_state_db_path(child_id)
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for media_id, root, role in released:
            key = root.partition(":")[2]
            row = db.execute(
                "SELECT result_media_ids FROM equations WHERE equation_key = ?", (key,)
            ).fetchone()
            if row and row[0] and media_id in json.loads(row[0]):
                await acquire_media_owner(
                    session,
                    media_id=media_id,
                    root_kind="flow_equation",
                    root_id=f"{child_id}:{key}",
                    role="result" if role.startswith("pending_") else role,
                )


async def release_flow_media_results(
    session: AsyncSession,
    *,
    flow_id: int,
    equation_keys: list[str] | None = None,
    ephemeral_only: bool = False,
) -> list[int]:
    """Release strong FlowEquation roots after invalidation or run cleanup."""
    conditions = [
        MediaOwner.root_kind == "flow_equation",
        MediaOwner.root_id.like(f"{flow_id}:%"),
    ]
    if equation_keys is not None:
        if not equation_keys:
            return []
        conditions.append(
            MediaOwner.root_id.in_([f"{flow_id}:{key}" for key in equation_keys])
        )
    if ephemeral_only:
        conditions.append(MediaOwner.role == "ephemeral")
    return await _release(session, *conditions)


async def reconcile_flow_media_results(
    session,
    *,
    flow_id,
    published_results,
    equation_keys=None,
    published_promotions=None,
    project_id=None,
):
    """Replay interrupted publications and invalidations on a cold start.

    Candidates come only from the flow's ledger. A surviving equation key
    may now publish a different result or no result at all.
    """
    prefix = f"{flow_id}:"
    query = select(
        MediaOwner.id,
        MediaOwner.root_id,
        MediaOwner.media_id,
        MediaOwner.role,
    ).where(
        MediaOwner.root_kind == "flow_equation",
        MediaOwner.root_id.like(f"{prefix}%"),
        MediaOwner.deleted_at.is_(None),
    )
    if equation_keys is not None:
        query = query.where(
            MediaOwner.root_id.in_([prefix + key for key in equation_keys])
        )
    rows = (await session.execute(query)).all()
    stale = []
    interrupted = {}
    for owner_id, root, media_id, role in rows:
        key = root[len(prefix) :]
        if media_id not in published_results.get(key, ()):
            stale.append(owner_id)
        elif published_promotions is not None and role in {
            "pending_container",
            "pending_independent",
        }:
            disposition = role.removeprefix("pending_")
            if published_promotions.get(key) == disposition:
                interrupted[key] = disposition
            else:
                stale.append(owner_id)
    released = await _release(session, MediaOwner.id.in_(stale)) if stale else []
    for key, disposition in interrupted.items():
        await finalize_flow_media_result(
            session,
            flow_id=flow_id,
            equation_key=key,
            media_ids=list(published_results[key]),
            disposition=disposition,
            project_id=project_id,
        )
    return released


async def retain_fork_results(session, *, parent_id, fork_id):
    """Transfer contextual retention to the fork before exposing its copied state."""
    # A pre-upgrade fork can contain inherited results but no ledger edges.
    # Match the copied state against contextual edges throughout its ancestry.
    visited = set()
    while parent_id is not None and parent_id not in visited:
        visited.add(parent_id)
        owners = (
            await session.execute(
                select(MediaOwner.media_id, MediaOwner.root_id, MediaOwner.role).where(
                    MediaOwner.root_kind == "flow_equation",
                    MediaOwner.root_id.like(f"{parent_id}:%"),
                    MediaOwner.deleted_at.is_(None),
                )
            )
        ).all()
        if owners:
            await _retain_matching_results(session, fork_id, owners)
        parent_id = await session.scalar(
            select(Flow.parent_id).where(Flow.id == parent_id)
        )


async def release_permanent_flow_results(session, flow_id):
    # Deleting the middle of a legacy fork chain severs the ancestry used to
    # find its inherited edges. Materialize those edges before detaching it.
    async for child_id in _descendants(session, flow_id):
        await retain_fork_results(session, parent_id=flow_id, fork_id=child_id)
    await release_flow_media_results(session, flow_id=flow_id)
