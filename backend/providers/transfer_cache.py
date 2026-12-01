"""Disposable STP transfer files and retirement of pre-cache receipt trees."""
import asyncio
import errno
import json
import re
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
    for name in ("generation-transfers", "provider-assets"):
        try:
            _discard(cache / name)
        except OSError as exc:
            log.warning("transfer cache cleanup deferred", path=str(cache / name), error_type=type(exc).__name__)


def _prune_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
            raise


def _discard_external_receipts(root: Path) -> None:
    # A Source is user-owned. Match the writer's exact two hash directories
    # and payload names; leave unrelated files and symlink targets untouched.
    if root.is_symlink() or not root.is_dir():
        return
    for key in root.iterdir():
        if not re.fullmatch("[0-9a-f]{32}", key.name) or key.is_symlink() or not key.is_dir():
            continue
        for envelope in key.iterdir():
            if not re.fullmatch("[0-9a-f]{64}", envelope.name) or envelope.is_symlink() or not envelope.is_dir():
                continue
            for file in envelope.iterdir():
                if re.fullmatch(r"(?:(?:render_\d+|state_\d+_\d+)\.[a-zA-Z0-9]{1,16}(?:\.tmp)?|(?:result|hashes)\.(?:json|tmp))", file.name):
                    if file.is_file() or file.is_symlink():
                        file.unlink()
            _prune_empty(envelope)
        _prune_empty(key)
    _prune_empty(root)


async def retire_legacy_receipts(settings, registry) -> None:
    from database import DatabaseMeta
    from portable_path import expand_profile_path

    for profile in settings.profiles:
        db = registry.get_database(profile.id)
        async with db.async_session_maker() as session:
            marker = await session.get(DatabaseMeta, "remove_stp_receipts_v1")
            if marker is None:
                continue

            private = {
                app_dirs.get_data_dir(), app_dirs.get_cache_dir(), app_dirs.get_uploads_dir(),
                app_dirs.get_profile_dir(profile.id),
                app_dirs.get_managed_staging_dir(profile.id, "generated"),
                app_dirs.get_managed_staging_dir(profile.id, "uploads"),
            }
            parents = private | {Path(settings.get_upload_directory())}
            parents.update(Path(folder.path) for folder in profile.folders if folder.path)
            parents.update(Path(root) for root in profile.legacy_managed_roots if root)
            for locator in json.loads(marker.value):
                path = Path(locator)
                if ".." in path.parts:
                    continue
                if path.parts[:1] in (("@data",), ("@cache",)):
                    path = Path(expand_profile_path(locator))
                elif not path.is_absolute():
                    path = app_dirs.get_profile_dir(profile.id) / path
                parents.add(path)

            complete = True
            for parent in parents:
                try:
                    clean = _discard if parent in private else _discard_external_receipts
                    await asyncio.to_thread(clean, parent / ".stp-receipts")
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
