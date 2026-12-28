"""Asset-level curation/organization compatibility projections and writes."""

from collections import defaultdict
from datetime import datetime

from sqlalchemy import select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from database import (
    Asset,
    AssetRevision,
    AssetMarker,
    AssetTag,
    Collection,
    CollectionAssetItem,
    CollectionItem,
    MediaMarker,
    MediaTag,
    Marker,
    Project,
    ProjectAsset,
    ProjectMedia,
    Tag,
    WorkingDocument,
)
from implicit_markers import implicit_markers_by_media
from utils.sql_chunks import SQL_IN_CHUNK_SIZE, sql_in_chunks


async def classify_media_assets(
    session: AsyncSession, media_ids: list[int] | set[int],
) -> dict[int, str]:
    """Classify Media IDs by browser visibility, mirroring the ordinary
    Asset-browser population (`_media_is_current_active_asset_payload` plus the
    Media-level gates every browser screen applies).

    Returns media_id -> kind:
    - 'asset': would appear as a card in All Assets right now
    - 'trashed': retained by a trashed/deleting Asset (or Media-level
      soft-delete/deletion-pending compatibility state)
    - 'expired': active Asset past its auto-delete deadline, hidden from
      browsers while awaiting the cleanup worker
    - 'revision': payload of a non-current revision of a live Asset
    - 'intermediate': bare contextual Media (chat/flow/container-owned) or
      ephemeral run output — never independently browsable
    - 'unavailable': browser-visible Asset whose payload is missing on disk or
      not yet ingested

    IDs without a MediaItem row are absent from the result.
    """
    from datetime import datetime

    from database import MediaItem

    ids = list(media_ids)
    if not ids:
        return {}

    media_rows = (
        await session.execute(
            select(
                MediaItem.id,
                MediaItem.deleted_at,
                MediaItem.deletion_pending_at,
                MediaItem.ephemeral_run_id,
                MediaItem.metadata_status,
                MediaItem.file_unavailable,
            ).where(MediaItem.id.in_(ids))
        )
    ).all()

    revision_rows = (
        await session.execute(
            select(
                AssetRevision.primary_media_id,
                Asset.state,
                Asset.deleted_at,
                Asset.expires_at,
                Asset.current_revision_id,
                AssetRevision.id,
            )
            .join(Asset, Asset.id == AssetRevision.asset_id)
            .where(
                AssetRevision.primary_media_id.in_(ids),
                AssetRevision.deleted_at.is_(None),
            )
        )
    ).all()
    asset_state: dict[int, str] = {}
    now = datetime.utcnow()
    rank = {"asset": 0, "revision": 1, "expired": 2, "trashed": 3}
    for media_id, state, asset_deleted_at, expires_at, current_revision_id, revision_id in revision_rows:
        if state != "active" or asset_deleted_at is not None:
            kind = "trashed"
        elif expires_at is not None and expires_at <= now:
            kind = "expired"
        elif current_revision_id != revision_id:
            kind = "revision"
        else:
            kind = "asset"
        prev = asset_state.get(media_id)
        if prev is None or rank[kind] < rank[prev]:
            asset_state[media_id] = kind

    result: dict[int, str] = {}
    for media_id, deleted_at, deletion_pending_at, ephemeral_run_id, metadata_status, file_unavailable in media_rows:
        if deleted_at is not None or deletion_pending_at is not None:
            result[media_id] = "trashed"
            continue
        kind = asset_state.get(media_id)
        if kind is None or ephemeral_run_id is not None:
            result[media_id] = "intermediate"
        elif kind == "asset" and (metadata_status != "completed" or file_unavailable):
            result[media_id] = "unavailable"
        else:
            result[media_id] = kind
    return result


async def media_compatibility_projections(
    session: AsyncSession, media_items: list,
) -> list[dict]:
    """Project canonical Asset state onto legacy Media-shaped responses.

    Technical payload fields still come from Media. Curation, organization,
    retention, and trash state come only from the Asset that retains the
    payload. Bare contextual Media deliberately has no such state.
    """
    if not media_items:
        return []

    media_ids = [item.id for item in media_items]
    revision_rows = (
        await session.execute(
            select(AssetRevision, Asset)
            .join(Asset, Asset.id == AssetRevision.asset_id)
            .where(
                AssetRevision.primary_media_id.in_(media_ids),
                AssetRevision.deleted_at.is_(None),
            )
        )
    ).all()
    revisions_by_media = {
        revision.primary_media_id: (revision, asset)
        for revision, asset in revision_rows
    }
    asset_ids = [asset.id for _, asset in revisions_by_media.values()]

    markers: dict[int, list[dict]] = defaultdict(list)
    tags: dict[int, list[dict]] = defaultdict(list)
    working_document_assets: set[int] = set()
    implicit_markers = await implicit_markers_by_media(session, media_ids)
    if asset_ids:
        marker_rows = (
            await session.execute(
                select(AssetMarker, Marker)
                .join(Marker, Marker.id == AssetMarker.marker_id)
                .where(
                    AssetMarker.asset_id.in_(asset_ids),
                    AssetMarker.deleted_at.is_(None),
                    AssetMarker.source != "suppressed",
                )
            )
        ).all()
        for association, marker in marker_rows:
            markers[association.asset_id].append(
                {**marker.to_dict(), "source": association.source}
            )
        tag_rows = (
            await session.execute(
                select(AssetTag, Tag)
                .join(Tag, Tag.id == AssetTag.tag_id)
                .where(
                    AssetTag.asset_id.in_(asset_ids),
                    AssetTag.deleted_at.is_(None),
                )
            )
        ).all()
        for association, tag in tag_rows:
            tags[association.asset_id].append(tag.to_dict())
        working_document_assets = set(
            await session.scalars(
                select(WorkingDocument.asset_id).where(
                    WorkingDocument.asset_id.in_(asset_ids),
                    WorkingDocument.deleted_at.is_(None),
                )
            )
        )

    from media_sidecars import summaries_by_media
    companion_summaries = await summaries_by_media(session, media_ids)
    projections: list[dict] = []
    for media in media_items:
        item = media.to_dict()
        item["sidecars"] = companion_summaries.get(media.id, [])
        item["media_id"] = media.id
        item["media_deleted_at"] = item.get("deleted_at")
        item["auto_delete_at"] = None
        item["expires_at"] = None
        item["markers"] = []
        item["tags"] = []
        item["has_working_document"] = False

        retained = revisions_by_media.get(media.id)
        if retained is not None:
            revision, asset = retained
            item.update(
                {
                    "asset_id": asset.id,
                    "revision_id": revision.id,
                    "asset_state": asset.state,
                    "deleted_at": (
                        asset.deleted_at.isoformat() if asset.deleted_at else None
                    ),
                    "expires_at": (
                        asset.expires_at.isoformat() if asset.expires_at else None
                    ),
                    "auto_delete_at": (
                        asset.expires_at.isoformat()
                        if asset.state == "active" and asset.expires_at
                        else None
                    ),
                    "title": asset.title,
                    "markers": [*markers[asset.id], *implicit_markers[media.id]],
                    "tags": tags[asset.id],
                    "has_working_document": asset.id in working_document_assets,
                }
            )
        projections.append(item)
    from utils.lineage import expand_media_lineage
    await expand_media_lineage(session, projections)
    return projections


async def asset_for_media(
    session: AsyncSession,
    media_id: int,
    *,
    promote: bool = False,
    origin_type: str = "organization_action",
) -> Asset | None:
    """Resolve Media to its stable Asset, optionally promoting it.

    Compatibility UI may still address a payload by Media id. Organization is
    Asset-only, so an explicit curation action promotes contextual Media rather
    than creating another Media-level source of truth.
    """
    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if revision is not None:
        asset = await session.get(Asset, revision.asset_id)
        if asset is None or asset.deleted_at is not None or asset.state != "active":
            return None
        return asset
    if not promote:
        return None

    from asset_service import create_asset_from_media

    return await create_asset_from_media(
        session,
        media_id=media_id,
        origin_type=origin_type,
        origin_id=str(media_id),
        idempotency_key=f"{origin_type}:media:{media_id}",
    )


async def asset_ids_for_media_ids(
    session: AsyncSession,
    media_ids: list[int] | set[int],
    *,
    promote: bool = False,
    origin_type: str = "organization_action",
) -> dict[int, int]:
    """Resolve a batch of Media ids to Asset ids, preserving input identity."""
    resolved: dict[int, int] = {}
    for media_id in dict.fromkeys(media_ids):
        asset = await asset_for_media(
            session,
            media_id,
            promote=promote,
            origin_type=origin_type,
        )
        if asset is not None:
            resolved[media_id] = asset.id
    return resolved


async def clear_asset_expiration(session: AsyncSession, asset_id: int) -> Asset | None:
    """Make an Asset durable after user curation.

    Asset lifecycle is canonical. Clear historical ``MediaItem.auto_delete_at``
    residue on the current payload as a one-way compatibility repair; Media
    availability never depends on that legacy field.
    """
    asset = await session.get(Asset, asset_id)
    if asset is None:
        return None
    asset.expires_at = None
    if asset.current_revision_id is not None:
        revision = await session.get(AssetRevision, asset.current_revision_id)
        if revision is not None:
            from database import MediaItem

            media = await session.get(MediaItem, revision.primary_media_id)
            if media is not None:
                media.auto_delete_at = None
    return asset


async def broadcast_assets_retained(
    session: AsyncSession, asset_ids: list[int] | set[int], ws_manager
) -> None:
    """Project a committed retention action to legacy and Asset-first clients."""
    ids = sorted(set(asset_ids))
    if not ids:
        return
    media_ids: list[int] = []
    for chunk in sql_in_chunks(ids):
        media_ids.extend(
            await session.scalars(
                select(AssetRevision.primary_media_id)
                .join(Asset, Asset.current_revision_id == AssetRevision.id)
                .where(
                    Asset.id.in_(chunk),
                    Asset.state == "active",
                    Asset.deleted_at.is_(None),
                    AssetRevision.deleted_at.is_(None),
                )
            )
        )
    for media_id in media_ids:
        await ws_manager.broadcast("auto_delete_removed", {"media_id": media_id})
    await ws_manager.broadcast(
        "assets_updated", {"asset_ids": ids, "fields": ["expires_at"]}
    )


async def broadcast_asset_organization_updated(
    session: AsyncSession,
    asset_ids: list[int] | set[int],
    ws_manager,
    *,
    fields: tuple[str, ...] = ("markers",),
) -> None:
    """Emit the full event pair every organization display surface consumes.

    Marker/tag state is Asset-level, but the display surfaces are a mix of
    Asset-first listeners (``assets_updated``, no payload — triggers refetch)
    and compatibility listeners that patch in place from ``media_updated``
    keyed by the current payload's media_id (grid tiles, slideshow, chat
    cards, job tiles, the useMarkers store). A write path that emits only
    ``assets_updated`` leaves every in-place surface stale until an unrelated
    refetch, so all Asset-level organization writes must go through here.
    """
    from database import MediaItem

    ids = sorted(set(asset_ids))
    if not ids:
        return
    # Chunked so every IN list inside the projection fits SQLite's bind cap.
    for chunk in sql_in_chunks(ids):
        media_items = list(
            await session.scalars(
                select(MediaItem)
                .join(AssetRevision, AssetRevision.primary_media_id == MediaItem.id)
                .join(Asset, Asset.current_revision_id == AssetRevision.id)
                .where(
                    Asset.id.in_(chunk),
                    Asset.deleted_at.is_(None),
                    AssetRevision.deleted_at.is_(None),
                )
            )
        )
        for projection in await media_compatibility_projections(session, media_items):
            if "expires_at" in fields and projection.get("expires_at") is None:
                await ws_manager.broadcast(
                    "auto_delete_removed", {"media_id": projection["media_id"]}
                )
            await ws_manager.broadcast(
                "media_updated",
                {
                    "media_id": projection["media_id"],
                    "asset_id": projection.get("asset_id"),
                    "fields": list(fields),
                    "media": projection,
                },
            )
    await ws_manager.broadcast(
        "assets_updated", {"asset_ids": ids, "fields": list(fields)}
    )


async def _add_live(session, model, lookup: dict, values: dict):
    existing = await session.scalar(
        select(model).where(
            *(getattr(model, key) == value for key, value in lookup.items()),
            model.deleted_at.is_(None),
        )
    )
    if existing is not None:
        return existing
    row = model(**values)
    session.add(row)
    await session.flush()
    return row


async def attach_asset_to_project(session: AsyncSession, project_id: int, asset_id: int):
    # Work that outlives its project (queued jobs, flow runs) must not revive
    # membership in, or retain output for, a deleted project.
    project = await session.get(Project, project_id)
    if project is None or project.deleted_at is not None:
        return None
    row = await _add_live(
        session,
        ProjectAsset,
        {"project_id": project_id, "asset_id": asset_id},
        {"project_id": project_id, "asset_id": asset_id},
    )
    await clear_asset_expiration(session, asset_id)
    return row


async def detach_asset_from_project(session: AsyncSession, project_id: int, asset_id: int) -> bool:
    row = await session.scalar(
        select(ProjectAsset).where(
            ProjectAsset.project_id == project_id,
            ProjectAsset.asset_id == asset_id,
            ProjectAsset.deleted_at.is_(None),
        )
    )
    if row is None:
        return False
    row.deleted_at = datetime.utcnow()
    await session.flush()
    return True


async def attach_asset_to_collection_section(
    session: AsyncSession,
    *,
    collection: Collection,
    section_id: int,
    asset_id: int,
    display_order: int,
) -> tuple[CollectionAssetItem | None, bool]:
    """Add one live Asset to a collection and apply collection retention semantics."""
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.state != "active" or asset.deleted_at is not None:
        return None, False
    existing = await session.scalar(
        select(CollectionAssetItem).where(
            CollectionAssetItem.collection_section_id == section_id,
            CollectionAssetItem.asset_id == asset_id,
            CollectionAssetItem.deleted_at.is_(None),
        )
    )
    await clear_asset_expiration(session, asset_id)
    if collection.project_id is not None:
        await attach_asset_to_project(session, collection.project_id, asset_id)
    if existing is not None:
        await session.flush()
        return existing, False
    row = CollectionAssetItem(
        collection_section_id=section_id,
        asset_id=asset_id,
        display_order=display_order,
    )
    session.add(row)
    await session.flush()
    return row, True


async def set_asset_marker(
    session: AsyncSession, *, asset_id: int, marker_id: int, add: bool
) -> bool:
    row = await session.scalar(
        select(AssetMarker).where(
            AssetMarker.asset_id == asset_id,
            AssetMarker.marker_id == marker_id,
            AssetMarker.deleted_at.is_(None),
        )
    )
    if add:
        await clear_asset_expiration(session, asset_id)
        if row is not None and row.source == "manual":
            await session.flush()
            return False
        if row is None:
            session.add(
                AssetMarker(asset_id=asset_id, marker_id=marker_id, source="manual")
            )
        else:
            row.source = "manual"
        await session.flush()
        return True
    if row is None:
        return False
    if row.source == "auto":
        row.source = "suppressed"
    else:
        row.deleted_at = datetime.utcnow()
    await session.flush()
    return True


async def set_asset_tag(
    session: AsyncSession, *, asset_id: int, tag_id: int, add: bool
) -> bool:
    row = await session.scalar(
        select(AssetTag).where(
            AssetTag.asset_id == asset_id,
            AssetTag.tag_id == tag_id,
            AssetTag.deleted_at.is_(None),
        )
    )
    if add:
        await clear_asset_expiration(session, asset_id)
        if row is not None:
            await session.flush()
            return False
        session.add(AssetTag(asset_id=asset_id, tag_id=tag_id))
        await session.flush()
        return True
    if row is None:
        return False
    row.deleted_at = datetime.utcnow()
    await session.flush()
    return True


async def clear_assets_expiration(session: AsyncSession, asset_ids) -> set[int]:
    """Batch ``clear_asset_expiration``; returns the ids that had an expiry."""
    from database import MediaItem

    expired: set[int] = set()
    for chunk in sql_in_chunks(dict.fromkeys(asset_ids)):
        for asset in await session.scalars(select(Asset).where(Asset.id.in_(chunk))):
            if asset.expires_at is not None:
                expired.add(asset.id)
            asset.expires_at = None
        for media in await session.scalars(
            select(MediaItem)
            .join(AssetRevision, AssetRevision.primary_media_id == MediaItem.id)
            .join(Asset, Asset.current_revision_id == AssetRevision.id)
            .where(Asset.id.in_(chunk), MediaItem.auto_delete_at.is_not(None))
        ):
            media.auto_delete_at = None
    return expired


async def set_assets_marker(
    session: AsyncSession, *, asset_ids, marker_id: int, add: bool
) -> tuple[list[int], set[int]]:
    """Batch ``set_asset_marker``: returns (changed ids, ids whose expiry cleared)."""
    ids = list(dict.fromkeys(asset_ids))
    rows: dict[int, AssetMarker] = {}
    for chunk in sql_in_chunks(ids):
        for row in await session.scalars(
            select(AssetMarker).where(
                AssetMarker.asset_id.in_(chunk),
                AssetMarker.marker_id == marker_id,
                AssetMarker.deleted_at.is_(None),
            )
        ):
            rows[row.asset_id] = row
    expired = await clear_assets_expiration(session, ids) if add else set()
    changed: list[int] = []
    now = datetime.utcnow()
    for asset_id in ids:
        row = rows.get(asset_id)
        if add:
            if row is not None and row.source == "manual":
                continue
            if row is None:
                session.add(
                    AssetMarker(asset_id=asset_id, marker_id=marker_id, source="manual")
                )
            else:
                row.source = "manual"
        else:
            if row is None:
                continue
            if row.source == "auto":
                row.source = "suppressed"
            else:
                row.deleted_at = now
        changed.append(asset_id)
    await session.flush()
    return changed, expired


async def set_assets_tags(
    session: AsyncSession, *, asset_ids, add_tag_ids, remove_tag_ids
) -> tuple[int, int, set[int], set[int]]:
    """Batch ``set_asset_tag`` over every (asset, tag) pair, adds before removes.

    Returns (added, removed, changed asset ids, ids whose expiry cleared).
    """
    ids = list(dict.fromkeys(asset_ids))
    add_tag_ids = list(dict.fromkeys(add_tag_ids))
    remove_tag_ids = list(dict.fromkeys(remove_tag_ids))
    tag_ids = list(dict.fromkeys([*add_tag_ids, *remove_tag_ids]))
    rows: dict[tuple[int, int], AssetTag] = {}
    half = SQL_IN_CHUNK_SIZE // 2  # Two IN lists share one statement's binds
    for tag_chunk in sql_in_chunks(tag_ids, half):
        for chunk in sql_in_chunks(ids, half):
            for row in await session.scalars(
                select(AssetTag).where(
                    AssetTag.asset_id.in_(chunk),
                    AssetTag.tag_id.in_(tag_chunk),
                    AssetTag.deleted_at.is_(None),
                )
            ):
                rows[(row.asset_id, row.tag_id)] = row
    expired = await clear_assets_expiration(session, ids) if add_tag_ids else set()
    added = removed = 0
    changed: set[int] = set()
    now = datetime.utcnow()
    for asset_id in ids:
        for tag_id in add_tag_ids:
            if (asset_id, tag_id) in rows:
                continue
            row = AssetTag(asset_id=asset_id, tag_id=tag_id)
            session.add(row)
            rows[(asset_id, tag_id)] = row
            added += 1
            changed.add(asset_id)
        for tag_id in remove_tag_ids:
            row = rows.pop((asset_id, tag_id), None)
            if row is None:
                continue
            row.deleted_at = now
            removed += 1
            changed.add(asset_id)
    await session.flush()
    return added, removed, changed, expired


async def mirror_media_associations_to_asset(
    session: AsyncSession,
    *,
    media_id: int,
    asset_id: int,
) -> None:
    """Consume historical Media organization into its stable Asset identity.

    The legacy rows are staging/migration residue, not a second live model.
    Once an Asset exists, move their meaning to canonical Asset associations
    and remove the old edges so later Media reads cannot drift.
    """
    marker_rows = list(
        await session.scalars(
            select(MediaMarker).where(MediaMarker.media_id == media_id)
        )
    )
    for marker in marker_rows:
        existing = await session.scalar(
            select(AssetMarker).where(
                AssetMarker.asset_id == asset_id,
                AssetMarker.marker_id == marker.marker_id,
                AssetMarker.deleted_at.is_(None),
            )
        )
        if marker.source == "suppressed":
            if existing is None:
                session.add(
                    AssetMarker(
                        asset_id=asset_id,
                        marker_id=marker.marker_id,
                        source="suppressed",
                        created_at=marker.created_at or datetime.utcnow(),
                    )
                )
            else:
                existing.source = "suppressed"
        elif existing is None:
            session.add(
                AssetMarker(
                    asset_id=asset_id,
                    marker_id=marker.marker_id,
                    source=marker.source,
                    created_at=marker.created_at or datetime.utcnow(),
                )
            )
        elif existing.source != "manual" or marker.source == "manual":
            existing.source = marker.source
        await session.delete(marker)

    tag_ids = list(
        await session.scalars(
            select(MediaTag.tag_id).where(MediaTag.media_id == media_id)
        )
    )
    for tag_id in tag_ids:
        await _add_live(
            session,
            AssetTag,
            {"asset_id": asset_id, "tag_id": tag_id},
            {"asset_id": asset_id, "tag_id": tag_id},
        )
    if tag_ids:
        tag_rows = list(
            await session.scalars(
                select(MediaTag).where(MediaTag.media_id == media_id)
            )
        )
        for row in tag_rows:
            await session.delete(row)

    project_rows = list(
        await session.scalars(
            select(ProjectMedia).where(ProjectMedia.media_id == media_id)
        )
    )
    for project_row in project_rows:
        project_id = project_row.project_id
        await attach_asset_to_project(session, project_id, asset_id)
        await session.delete(project_row)

    collection_items = list(
        await session.scalars(select(CollectionItem).where(CollectionItem.media_id == media_id))
    )
    for collection_item in collection_items:
        await _add_live(
            session,
            CollectionAssetItem,
            {"collection_section_id": collection_item.collection_section_id, "asset_id": asset_id},
            {
                "collection_section_id": collection_item.collection_section_id,
                "asset_id": asset_id,
                "display_order": collection_item.display_order,
                "added_at": collection_item.added_at,
            },
        )
        await session.delete(collection_item)

    if marker_rows or tag_ids or collection_items:
        await clear_asset_expiration(session, asset_id)
    await session.flush()


async def media_ids_with_staged_associations(
    session: AsyncSession,
    media_ids: list[int] | set[int],
) -> set[int]:
    """Return batch members that have legacy organization rows to migrate."""
    ids = list(media_ids)
    if not ids:
        return set()
    rows = await session.scalars(
        union_all(
            select(MediaMarker.media_id).where(MediaMarker.media_id.in_(ids)),
            select(MediaTag.media_id).where(MediaTag.media_id.in_(ids)),
            select(ProjectMedia.media_id).where(ProjectMedia.media_id.in_(ids)),
            select(CollectionItem.media_id).where(CollectionItem.media_id.in_(ids)),
        )
    )
    return set(rows)
