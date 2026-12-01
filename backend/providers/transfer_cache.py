"""Disposable STP transfer files and retirement of pre-cache receipt trees."""
import asyncio
import json
import shutil
from pathlib import Path

import app_dirs
from core.logging import get_logger

log = get_logger(__name__)


def transfer_cache_dir() -> Path:
    root = app_dirs.get_cache_dir() / "generation-transfers"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _discard(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def cleanup_at_startup() -> None:
    # Called before provider connections or generation workers start.
    cache = app_dirs.get_cache_dir()
    _discard(cache / "generation-transfers")
    _discard(cache / "provider-assets")


async def retire_legacy_receipts(settings, registry) -> None:
    from database import DatabaseMeta
    from portable_path import expand_profile_path

    for profile in settings.profiles:
        db = registry.get_database(profile.id)
        async with db.async_session_maker() as session:
            marker = await session.get(DatabaseMeta, "remove_stp_receipts_v1")
            if marker is None:
                continue

            parents = {
                app_dirs.get_data_dir(), app_dirs.get_cache_dir(), Path(settings.get_upload_directory()),
                app_dirs.get_profile_dir(profile.id),
                app_dirs.get_managed_staging_dir(profile.id, "generated"),
                app_dirs.get_managed_staging_dir(profile.id, "uploads"),
            }
            source_roots = {Path(folder.path) for folder in profile.folders if folder.path}
            source_roots.update(Path(root) for root in profile.legacy_managed_roots if root)
            parents.update(source_roots)
            owned_roots = [root.resolve() for root in (
                *source_roots, app_dirs.get_profile_dir(profile.id), Path(settings.get_upload_directory())
            )]
            for locator in json.loads(marker.value):
                path = Path(locator)
                if ".." in path.parts:
                    continue
                if path.parts[:1] in (("@data",), ("@cache",)):
                    path = Path(expand_profile_path(locator))
                elif not path.is_absolute():
                    path = app_dirs.get_profile_dir(profile.id) / path
                # Imported/restored databases may carry absolute locators from
                # another installation. Only visit currently owned locations.
                if any(path.resolve().is_relative_to(root) for root in owned_roots):
                    parents.add(path)

            complete = True
            for parent in parents:
                try:
                    await asyncio.to_thread(_discard, parent / ".stp-receipts")
                except OSError as exc:
                    # A source can be mounted read-only. Retry next startup
                    # without preventing the rest of the profile from loading.
                    log.warning("legacy receipt cleanup deferred", profile=profile.id,
                                path=str(parent), error_type=type(exc).__name__)
                    complete = False
            if not complete:
                continue

            await session.delete(marker)
            await session.commit()
