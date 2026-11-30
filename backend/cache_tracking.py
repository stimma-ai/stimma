"""Helpers to associate derived local cache files with owning MediaItem rows.

Reuses ``MediaThumbnailCache`` so ``delete_operations`` automatically snapshots
and unlinks every derived file (reference-prep, frame-strip, controlnet,
paint layers, agent-vision snapshots) when the source media is permanently
deleted.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger

log = get_logger(__name__)


def _managed_object_key_for_path(path: Path, profile_id: str) -> str | None:
    try:
        from storage_service import managed_object_root

        root = managed_object_root(profile_id).resolve()
        rel = path.resolve(strict=False).relative_to(root)
    except (ValueError, OSError):
        return None
    if not rel.parts:
        return None
    return rel.as_posix()


async def _resolve_media_ids_for_source(
    session: AsyncSession,
    source_path: str | Path,
    profile_id: str,
) -> list[int]:
    from database import MediaItem, MediaThumbnailCache, StorageObject

    raw = str(source_path)
    p = Path(source_path)
    candidates = {raw}
    try:
        candidates.add(str(p.resolve(strict=False)))
    except OSError:
        pass

    media_ids = set(
        await session.scalars(
            select(MediaItem.id).where(MediaItem.file_path.in_(list(candidates)))
        )
    )

    if not media_ids:
        obj_key = _managed_object_key_for_path(p, profile_id)
        if obj_key:
            storage_ids = list(
                await session.scalars(
                    select(StorageObject.id).where(StorageObject.object_key == obj_key)
                )
            )
            if storage_ids:
                media_ids.update(
                    await session.scalars(
                        select(MediaItem.id).where(
                            MediaItem.storage_object_id.in_(storage_ids)
                        )
                    )
                )

    if not media_ids:
        # Chained derivation: e.g. video -> extracted frame -> cropped/controlnet prep.
        media_ids.update(
            await session.scalars(
                select(MediaThumbnailCache.media_id).where(
                    or_(
                        MediaThumbnailCache.cache_path.in_(list(candidates)),
                    )
                )
            )
        )

    return sorted(media_ids)


async def track_derived_cache_paths(
    cache_paths: Iterable[str | Path],
    *,
    source_path: str | Path | None = None,
    media_id: int | None = None,
    session: Optional[AsyncSession] = None,
    profile_id: str | None = None,
) -> list[int]:
    """Record ``cache_paths`` in ``MediaThumbnailCache`` for the owning Media.

    Best-effort: failures are logged at debug level so preview/generation paths
    never fail if called outside a live DB context.
    """
    normalized_paths = [str(p) for p in cache_paths if p]
    if not normalized_paths:
        return []
    if media_id is None and not source_path:
        return []

    try:
        from datetime import datetime

        from core.profile_context import get_current_profile
        from database import MediaThumbnailCache
        from database_registry import get_database_registry

        resolved_profile = profile_id or get_current_profile()

        async def _record(active_session: AsyncSession) -> list[int]:
            if media_id is not None:
                ids = [int(media_id)]
            else:
                assert source_path is not None
                ids = await _resolve_media_ids_for_source(
                    active_session, source_path, resolved_profile
                )
            if not ids:
                return []
            now = datetime.utcnow()
            rows = [
                {"media_id": mid, "cache_path": path_str, "created_at": now}
                for mid in ids
                for path_str in normalized_paths
            ]
            await active_session.execute(
                sqlite_insert(MediaThumbnailCache)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["media_id", "cache_path"])
            )
            return ids

        if session is not None:
            return await _record(session)

        db = get_database_registry().get_database(resolved_profile)
        async with db.async_session_maker() as owned_session:
            ids = await _record(owned_session)
            if ids:
                await owned_session.commit()
            return ids
    except Exception as exc:  # noqa: BLE001
        log.debug(f"Could not track derived cache paths: {exc}")
        return []
