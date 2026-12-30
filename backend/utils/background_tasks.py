"""Background tasks for media monitoring and cleanup."""
import asyncio
from typing import Any
from core.logging import get_logger
from datetime import datetime
from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from utils.schema_media import PICKER_KINDS, coerce_media_ref, iter_media_leaves
from database import Asset, AssetRevision, MediaItem
from database_registry import get_database_registry
from config import get_settings
from background_work_filters import background_phase_enabled, media_eligible_for_background_work

log = get_logger(__name__)

# The cleanup loop normally sleeps until the earliest deadline it observed.
# Generation can introduce a much earlier deadline while that sleep is in
# progress, so producers wake the loop after the transaction commits.
_cleanup_schedule_changed = asyncio.Event()

_DIRECT_MEDIA_INPUT_KEYS = {
    "input_images",
    "mask",
    "input_videos",
    "input_audios",
    "media_id",
    "media_ids",
    "set_id",
}


def notify_asset_expiration_changed() -> None:
    """Wake the Asset-expiration scheduler after a committed deadline change."""
    _cleanup_schedule_changed.set()


def generation_input_media_ids(parameters: dict[str, Any], *, schema=None, include_inspiration: bool = True) -> list[int]:
    """Collect explicit Media identities from an accepted tool invocation."""
    found: set[int] = set()

    def collect(value: Any) -> None:
        media_id = coerce_media_ref(value)
        if media_id is not None:
            found.add(media_id)
            return
        if isinstance(value, list):
            for item in value:
                collect(item)
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "inspired_by_media_id" and not include_inspiration:
                    continue
                if (
                    key in _DIRECT_MEDIA_INPUT_KEYS
                    or key.endswith("_media_id")
                    or key.endswith("_media_ids")
                ):
                    collect(item)

    for key, value in parameters.items():
        if key == "inspired_by_media_id" and not include_inspiration:
            continue
        if isinstance(value, dict) or (
            key in _DIRECT_MEDIA_INPUT_KEYS
            or key.endswith("_media_id")
            or key.endswith("_media_ids")
        ):
            collect(value)
    for path, value, _ in iter_media_leaves(parameters, schema):
        if include_inspiration or path[0] != "inspired_by_media_id":
            collect(value)
    for name, prop in ((schema or {}).get("properties") or {}).items():
        if not include_inspiration and name == "inspired_by_media_id":
            continue
        if isinstance(prop, dict) and prop.get("x-control") in PICKER_KINDS:
            collect(parameters.get(name))
    return sorted(found)


async def _wait_for_cleanup_schedule(timeout: float) -> None:
    try:
        await asyncio.wait_for(_cleanup_schedule_changed.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        _cleanup_schedule_changed.clear()

# Processing phases to monitor
BROADCAST_PHASES = ['metadata', 'clip', 'face_detection', 'speech']
IDLE_RECONCILIATION_SECONDS = 60


async def monitor_media_changes(ws_manager):
    """
    Background task to monitor for new media additions per profile and broadcast via WebSocket.
    Checks each profile database periodically and emits profile-scoped 'media_added' events
    when new items are detected.
    """
    from core.profile_context import ProfileScope

    last_counts_by_profile: dict[str, int] = {}

    while True:
        try:
            # Inserts normally arrive through websocket/IPC paths. This is only
            # a crash-recovery reconciliation, not a UI refresh clock.
            await asyncio.sleep(IDLE_RECONCILIATION_SECONDS)

            settings = get_settings()
            registry = get_database_registry()
            active_profile_ids: set[str] = set()

            for profile in settings.profiles:
                # Skip profiles not in registry (may have been removed)
                if not registry.has_profile(profile.id):
                    continue
                active_profile_ids.add(profile.id)
                db = registry.get_database(profile.id)
                async with db.async_session_maker() as session:
                    result = await session.execute(select(func.count()).select_from(MediaItem))
                    current_total = result.scalar() or 0

                previous_total = last_counts_by_profile.get(profile.id)
                if previous_total is not None and current_total > previous_total:
                    new_count = current_total - previous_total
                    log.info(
                        f"MEDIA MONITOR: Detected {new_count} new items in profile {profile.id} (total: {current_total})"
                    )
                    with ProfileScope(profile.id):
                        await ws_manager.broadcast(
                            'media_added',
                            {
                                'profile_id': profile.id,
                                'count': new_count,
                                'total': current_total,
                                'timestamp': datetime.now().isoformat(),
                            },
                            include_profile=True,
                        )

                last_counts_by_profile[profile.id] = current_total

            for stale_profile_id in list(last_counts_by_profile):
                if stale_profile_id not in active_profile_ids:
                    last_counts_by_profile.pop(stale_profile_id, None)

        except asyncio.CancelledError:
            log.info("MEDIA MONITOR: Shutting down")
            break
        except Exception as e:
            log.error(f"MEDIA MONITOR: Error: {e}", exc_info=True)
            await asyncio.sleep(30)  # Longer sleep on error


async def cleanup_expired_images(ws_manager):
    """
    Background task to automatically mark expired generated images as deleted.
    Dynamically schedules based on next expiration time, with fallback to periodic checks.

    """
    from cleanup_service import CleanupService

    cleanup_service = CleanupService()

    log.info("CLEANUP: Auto-delete cleanup task started, waiting 5 seconds before first check...")

    # Initial delay before first check
    await asyncio.sleep(5)

    log.info("CLEANUP: Beginning cleanup loop")

    while True:
        try:
            # Run cleanup for ALL profile databases
            settings = get_settings()
            registry = get_database_registry()

            expired_assets_by_profile: dict[str, list[int]] = {}
            legacy_media_by_profile: dict[str, list[int]] = {}
            earliest_expiration = None

            for profile in settings.profiles:
                # Skip profiles not in registry (may have been removed)
                if not registry.has_profile(profile.id):
                    continue

                # Get folder configs for this profile
                folder_configs = {folder.path: folder for folder in profile.folders}

                # Run cleanup on this profile's database
                db = registry.get_database(profile.id)
                async with db.async_session_maker() as session:
                    asset_ids, media_ids, next_expiration = (
                        await cleanup_service.cleanup_expired_images(session, folder_configs)
                    )
                    if asset_ids:
                        expired_assets_by_profile[profile.id] = asset_ids
                    if media_ids:
                        legacy_media_by_profile[profile.id] = media_ids

                    # Track earliest expiration across all profiles
                    if next_expiration:
                        if earliest_expiration is None or next_expiration < earliest_expiration:
                            earliest_expiration = next_expiration

            next_expiration = earliest_expiration

            for profile_id, asset_ids in expired_assets_by_profile.items():
                await ws_manager.broadcast(
                    "assets_trashed",
                    {
                        "asset_ids": asset_ids,
                        "reason": "auto_delete_expired",
                        "profile_id": profile_id,
                    },
                    include_profile=False,
                )
            for profile_id, media_ids in legacy_media_by_profile.items():
                event = "media_bulk_deleted" if len(media_ids) > 1 else "media_deleted"
                payload = (
                    {"media_ids": media_ids}
                    if len(media_ids) > 1
                    else {"media_id": media_ids[0]}
                )
                await ws_manager.broadcast(
                    event,
                    {
                        **payload,
                        "reason": "auto_delete_expired",
                        "profile_id": profile_id,
                    },
                    include_profile=False,
                )

            # Calculate next sleep duration
            if next_expiration:
                # Sleep until next expiration, with a small buffer
                now = datetime.utcnow()
                sleep_seconds = (next_expiration - now).total_seconds() + 1  # +1 second buffer

                # If already expired or very soon, check immediately (but at least 1 second)
                # Otherwise clamp between 1 second and 300 seconds (5 minutes max)
                if sleep_seconds < 1:
                    sleep_seconds = 1
                else:
                    sleep_seconds = min(sleep_seconds, 300)

                log.info(f"CLEANUP: Next expiration in {sleep_seconds:.1f} seconds at {next_expiration.isoformat()}")
            else:
                # No pending expirations, check again in 60 seconds
                sleep_seconds = 60
                log.debug("CLEANUP: No pending expirations, checking again in 60 seconds")

            await _wait_for_cleanup_schedule(sleep_seconds)

        except asyncio.CancelledError:
            log.info("CLEANUP: Shutting down")
            break
        except Exception as e:
            log.error(f"CLEANUP: Error during cleanup: {e}", exc_info=True)
            await asyncio.sleep(60)  # Wait 60 seconds on error before retrying


async def cleanup_ephemeral_media():
    """Crash sweeper for orphaned one-shot flow-as-tool ephemeral media.

    Ephemeral media are hard-deleted by the one-shot runner at run end; this sweeps
    anything a crashed run left behind (rows + files), per profile, at startup and
    periodically. The grace period in cleanup_ephemeral_media protects in-flight runs.
    """
    from cleanup_service import CleanupService

    cleanup_service = CleanupService()

    # Small initial delay so it doesn't compete with startup migrations/init.
    await asyncio.sleep(15)

    log.info("EPHEMERAL CLEANUP: sweeper started")

    while True:
        try:
            settings = get_settings()
            registry = get_database_registry()

            total = 0
            for profile in settings.profiles:
                if not registry.has_profile(profile.id):
                    continue
                db = registry.get_database(profile.id)
                async with db.async_session_maker() as session:
                    total += await cleanup_service.cleanup_ephemeral_media(session)

            if total:
                log.info(f"EPHEMERAL CLEANUP: swept {total} orphaned ephemeral media")

            # Run every 10 minutes — orphans are rare and the grace period is 30m.
            await asyncio.sleep(600)

        except asyncio.CancelledError:
            log.info("EPHEMERAL CLEANUP: Shutting down")
            break
        except Exception as e:
            log.error(f"EPHEMERAL CLEANUP: Error during sweep: {e}", exc_info=True)
            await asyncio.sleep(600)


async def cleanup_empty_unnamed_entities(ws_manager):
    """Reap abandoned empty, unnamed collections/flows/chats older than 12 hours.

    Covers both the ongoing case and the first-deploy backlog: it runs shortly
    after startup and then hourly, so any husks already older than 12h are
    swept on the very first pass — no special one-time migration needed.

    An object is only reaped if the user never gave it identity or content: a
    collection with no name and no assets, a flow with no name whose program is the
    untouched placeholder and whose chat has no messages, or a standalone chat
    with an auto-generated name and no messages. See
    ``CleanupService.cleanup_empty_unnamed_entities``.
    """
    from cleanup_service import CleanupService
    from core.profile_context import ProfileScope

    cleanup_service = CleanupService()

    # Let startup (migrations, deferred init) settle before the first sweep.
    await asyncio.sleep(30)

    log.info("HUSK CLEANUP: sweeper started")

    while True:
        try:
            settings = get_settings()
            registry = get_database_registry()

            for profile in settings.profiles:
                if not registry.has_profile(profile.id):
                    continue
                db = registry.get_database(profile.id)
                with ProfileScope(profile.id):
                    async with db.async_session_maker() as session:
                        reaped = await cleanup_service.cleanup_empty_unnamed_entities(session)

                total = sum(len(ids) for ids in reaped.values())
                if total:
                    log.info(
                        "HUSK CLEANUP: reaped %d empty husk(s) for profile %s "
                        "(collections=%d flows=%d chats=%d)",
                        total, profile.id, len(reaped["collections"]),
                        len(reaped["flows"]), len(reaped["chats"]),
                    )
                for collection_id in reaped["collections"]:
                    await ws_manager.broadcast(
                        "collection_deleted",
                        {"collection_id": collection_id, "reason": "auto_delete_empty",
                         "profile_id": profile.id},
                        include_profile=False,
                    )
                for flow_id in reaped["flows"]:
                    await ws_manager.broadcast(
                        "flow_deleted",
                        {"flow_id": flow_id, "reason": "auto_delete_empty",
                         "profile_id": profile.id},
                        include_profile=False,
                    )
                for chat_id in reaped["chats"]:
                    await ws_manager.broadcast(
                        "chat_deleted",
                        {"chat_id": chat_id, "reason": "auto_delete_empty",
                         "profile_id": profile.id},
                        include_profile=False,
                    )

            # Empty husks accrue slowly; an hourly sweep is plenty and keeps the
            # 12h cutoff to roughly ±1h granularity.
            await asyncio.sleep(3600)

        except asyncio.CancelledError:
            log.info("HUSK CLEANUP: Shutting down")
            break
        except Exception as e:
            log.error(f"HUSK CLEANUP: Error during sweep: {e}", exc_info=True)
            await asyncio.sleep(3600)


async def _broadcast_profile_processing_stats(ws_manager, registry, profile_id: str, phase_stats: dict):
    """
    Broadcast a profile-scoped `processing_stats` event for ``profile_id``.

    Includes ``profile_phase_stats`` (the full snapshot returned by
    ``GET /processing/stats``) so scoped clients update directly without
    re-reading, and never aggregates or leaks stats from other profiles.
    """
    from core.profile_context import ProfileScope
    from routes.processing import compute_processing_stats

    payload: dict[str, Any] = {
        'phase_stats': phase_stats,
        'profile_id': profile_id,
    }
    with ProfileScope(profile_id):
        try:
            db = registry.get_database(profile_id)
            async with db.async_session_maker() as session:
                payload['profile_phase_stats'] = await compute_processing_stats(session)
        except Exception as e:
            # Clients for this profile will fall back to re-reading /api/processing/stats.
            log.warning(f"PROCESSING STATS MONITOR: per-profile stats failed for {profile_id}: {e}")
        await ws_manager.broadcast('processing_stats', payload, include_profile=True)


async def monitor_processing_stats(ws_manager):
    """
    Background task to monitor processing stats per profile and broadcast via WebSocket.
    This bridges the multiprocessing gap - the ingestion worker runs in a separate
    process and can't access WebSocket connections, so this task queries each profile's DB
    and broadcasts profile-scoped stats from the main web server process.

    Uses a single aggregated query per profile and 1-second interval. The query returns
    only counters (never media rows), while changed snapshots let first-run
    imports visibly advance without coupling UI cadence to SQLite batch size.

    This monitor deliberately keeps the same interval while idle. Source-folder
    changes happen in another process and can begin and finish between polls;
    backing off to the general 60-second reconciliation interval leaves OOBE
    imports with no progress or live Asset refresh for up to a minute.
    """
    from core.profile_context import ProfileScope
    from sqlalchemy import case

    last_phase_stats_by_profile: dict[str, dict] = {}
    sleep_seconds = 1
    while True:
        try:
            await asyncio.sleep(sleep_seconds)

            settings = get_settings()
            registry = get_database_registry()
            active_profile_ids: set[str] = set()

            for profile in settings.profiles:
                # Skip profiles not in registry (may have been removed)
                if not registry.has_profile(profile.id):
                    continue
                active_profile_ids.add(profile.id)

                phase_stats = {}
                for phase in BROADCAST_PHASES:
                    phase_stats[phase] = {status: 0 for status in ['pending', 'processing', 'completed', 'failed']}
                    # Include enabled state so toggling a phase refreshes clients
                    # even when none of the database counters changed.
                    phase_stats[phase]['enabled'] = background_phase_enabled(settings, phase)

                db = registry.get_database(profile.id)
                async with db.async_session_maker() as session:
                    # Build a single query that counts all phase/status combinations
                    columns = []
                    for phase in BROADCAST_PHASES:
                        status_col = getattr(MediaItem, f"{phase}_status")
                        for status in ['pending', 'processing', 'completed', 'failed']:
                            columns.append(
                                func.sum(case((status_col == status, 1), else_=0)).label(f"{phase}_{status}")
                            )

                    result = await session.execute(
                        select(*columns).where(
                            media_eligible_for_background_work()
                        )
                    )
                    row = result.one()

                    for phase in BROADCAST_PHASES:
                        for status in ['pending', 'processing', 'completed', 'failed']:
                            phase_stats[phase][status] = getattr(row, f"{phase}_{status}") or 0

                previous_phase_stats = last_phase_stats_by_profile.get(profile.id)
                # An unchanged snapshot cannot update the UI. Avoid generating a
                # websocket event and its downstream render/reconciliation work.
                if phase_stats != previous_phase_stats:
                    previous_metadata_completed = (
                        previous_phase_stats.get('metadata', {}).get('completed', 0)
                        if previous_phase_stats is not None
                        else 0
                    )
                    metadata_completed = phase_stats['metadata']['completed']
                    await _broadcast_profile_processing_stats(
                        ws_manager, registry, profile.id, phase_stats
                    )
                    # Metadata completion materializes Source files as Assets in
                    # the ingestion subprocess. Bridge that cross-process change
                    # back to Asset views for this profile only.
                    if metadata_completed != previous_metadata_completed:
                        with ProfileScope(profile.id):
                            await ws_manager.broadcast(
                                'assets_updated',
                                {
                                    'fields': ['source_ingestion'],
                                    'profile_id': profile.id,
                                },
                                include_profile=True,
                            )
                    last_phase_stats_by_profile[profile.id] = phase_stats

            for stale_profile_id in list(last_phase_stats_by_profile):
                if stale_profile_id not in active_profile_ids:
                    last_phase_stats_by_profile.pop(stale_profile_id, None)

        except asyncio.CancelledError:
            log.info("PROCESSING STATS MONITOR: Shutting down")
            break
        except Exception as e:
            log.error(f"PROCESSING STATS MONITOR: Error: {e}", exc_info=True)
            await asyncio.sleep(5)  # Longer sleep on error


async def clear_auto_delete_for_media(session: AsyncSession, media_ids: list[int], ws_manager=None):
    """
    Clear auto-delete settings for media items when they are tagged, marked, or collected.
    This prevents auto-deletion of images that the user has actively curated.

    Args:
        session: Database session
        media_ids: List of media item IDs to clear auto-delete for
        ws_manager: WebSocket manager for broadcasting events
    """
    if not media_ids:
        return

    # Fetch every requested Media: the Asset deadline may still be populated
    # even when the legacy Media deadline has already been cleared.
    query = select(MediaItem).where(MediaItem.id.in_(media_ids))
    result = await session.execute(query)
    media_items = result.scalars().all()

    # Clear both the legacy payload deadline and canonical Asset deadline.
    affected_media_ids = []
    for media_item in media_items:
        if media_item.auto_delete_at is not None:
            media_item.auto_delete_at = None
            affected_media_ids.append(media_item.id)
            log.info(f"Cleared auto-delete for media {media_item.id}")

    asset_rows = (
        await session.execute(
            select(Asset, AssetRevision.primary_media_id)
            .join(AssetRevision, AssetRevision.asset_id == Asset.id)
            .where(
                AssetRevision.primary_media_id.in_(media_ids),
                AssetRevision.deleted_at.is_(None),
                Asset.deleted_at.is_(None),
            )
        )
    ).all()
    affected_asset_ids = []
    for asset, media_id in asset_rows:
        if asset.expires_at is not None:
            asset.expires_at = None
            affected_asset_ids.append(asset.id)
            if media_id not in affected_media_ids:
                affected_media_ids.append(media_id)

    if not affected_media_ids and not affected_asset_ids:
        return

    await session.commit()

    # Broadcast WebSocket events to update UI when called from an app process.
    if ws_manager is not None:
        for media_id in affected_media_ids:
            await ws_manager.broadcast('auto_delete_removed', {
                'media_id': media_id
            })
        if affected_asset_ids:
            await ws_manager.broadcast('assets_updated', {
                'asset_ids': affected_asset_ids,
                'fields': ['expires_at'],
            })


async def monitor_system_warnings(ws_manager):
    """
    Background task to monitor system requirements and broadcast warnings.
    Checks FFmpeg availability every 5 minutes and broadcasts events when status changes.
    """
    from ffmpeg_checker import get_ffmpeg_checker

    # Track active warnings to detect state changes
    active_warning = None

    while True:
        try:
            await asyncio.sleep(300)  # Check every 5 minutes

            checker = get_ffmpeg_checker()
            health = checker.check_health()
            warning = checker.warning_for_health(health)
            next_warning = warning["type"] if warning else None

            if active_warning != next_warning:
                if active_warning:
                    await ws_manager.broadcast(
                        'system_warning_cleared', {'type': active_warning}, include_profile=False
                    )
                if warning:
                    log.warning("SYSTEM WARNING: FFmpeg installation unhealthy", health=health)
                    await ws_manager.broadcast('system_warning', warning, include_profile=False)
                else:
                    log.info("SYSTEM WARNING: FFmpeg is now available")
                active_warning = next_warning

        except asyncio.CancelledError:
            log.info("SYSTEM WARNINGS MONITOR: Shutting down")
            break
        except Exception as e:
            log.error(f"SYSTEM WARNINGS MONITOR: Error: {e}", exc_info=True)
            await asyncio.sleep(300)  # Wait 5 minutes on error before retrying
