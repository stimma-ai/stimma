"""Session workspace directory management."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path
import shutil

import app_dirs
from core.logging import get_logger
from core.profile_context import get_current_profile
from project_service import (
    get_project_chat_workspace_dir,
    get_project_root,
    get_project_workspace_dir,
)

log = get_logger(__name__)

_MIGRATION_DONE_FILE = "workspace_dir_migration_done"
_MIGRATION_AMBIGUOUS_FILE = "workspace_dir_migration_ambiguous.json"


def get_chats_root(profile_id: str | None = None) -> Path:
    """Return the current profile's private chats root."""
    resolved_profile_id = profile_id or get_current_profile()
    return app_dirs.get_profile_dir(profile_id=resolved_profile_id) / "chats"


def get_chat_root(chat_id: int, profile_id: str | None = None) -> Path:
    """Return the current profile's directory for a non-project chat."""
    return get_chats_root(profile_id=profile_id) / str(chat_id)


def get_chat_workspace_dir(chat_id: int, profile_id: str | None = None) -> Path:
    """Return the durable profile-scoped workspace path for a non-project chat."""
    return get_chat_root(chat_id, profile_id=profile_id) / "workspace"


def get_legacy_chat_workspaces_root(profile_id: str | None = None) -> Path:
    """Return the profile-scoped legacy cache workspaces root."""
    resolved_profile_id = profile_id or get_current_profile()
    return app_dirs.get_cache_dir() / "profiles" / resolved_profile_id / "workspaces"


def get_legacy_chat_workspace_dir(chat_id: int, profile_id: str | None = None) -> Path:
    """Return the old cache-backed workspace path for a non-project chat."""
    return get_legacy_chat_workspaces_root(profile_id=profile_id) / str(chat_id)


def get_workspace_dir(
    chat_id: int,
    project_id: int | None = None,
    profile_id: str | None = None,
) -> Path:
    """Get or create the workspace directory for a chat session."""
    if project_id is not None:
        workspace = get_project_chat_workspace_dir(
            project_id, chat_id, profile_id=profile_id
        )
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    workspace = get_chat_workspace_dir(chat_id, profile_id=profile_id)
    legacy_workspace = get_legacy_chat_workspace_dir(chat_id, profile_id=profile_id)

    if legacy_workspace.exists() and not workspace.exists():
        workspace.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(legacy_workspace), str(workspace))

    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def get_project_workspace(
    project_id: int | None, profile_id: str | None = None
) -> Path | None:
    if project_id is None:
        return None
    workspace = get_project_workspace_dir(project_id, profile_id=profile_id)
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _chat_workspace_path(
    chat_id: int,
    project_id: int | None,
    profile_id: str | None = None,
) -> Path:
    """Where a chat's workspace lives, without creating it."""
    if project_id is not None:
        return (
            get_project_root(project_id, profile_id=profile_id)
            / "chats"
            / str(chat_id)
            / "workspace"
        )
    return get_chat_workspace_dir(chat_id, profile_id=profile_id)


def _remove_empty_dirs(path: Path, stop: Path) -> None:
    """Remove ``path`` and empty ancestors up to (not including) ``stop``."""
    try:
        path.relative_to(stop)
    except ValueError:
        return
    while path != stop and path.exists():
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


def move_chat_workspace(
    chat_id: int,
    from_project_id: int | None,
    to_project_id: int | None,
    profile_id: str | None = None,
) -> Path:
    """Move a chat's workspace when the chat moves between projects.

    Returns the destination. A missing source just means there's nothing to
    move yet. Files already at the destination are kept; on a name clash the
    moving file wins only if the destination entry doesn't exist.
    """
    resolved_profile_id = profile_id or get_current_profile()
    source = _chat_workspace_path(
        chat_id, from_project_id, profile_id=resolved_profile_id
    )
    if from_project_id is None and not source.exists():
        legacy = get_legacy_chat_workspace_dir(chat_id, profile_id=resolved_profile_id)
        if legacy.exists():
            source = legacy
    destination = _chat_workspace_path(
        chat_id, to_project_id, profile_id=resolved_profile_id
    )
    if source == destination or not source.exists():
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        shutil.move(str(source), str(destination))
    else:
        for entry in list(source.iterdir()):
            target = destination / entry.name
            if not target.exists():
                shutil.move(str(entry), str(target))
        if not any(source.iterdir()):
            source.rmdir()

    stop = (
        get_project_root(from_project_id, profile_id=resolved_profile_id)
        if from_project_id is not None
        else app_dirs.get_profile_dir(profile_id=resolved_profile_id)
    )
    _remove_empty_dirs(source.parent, stop)
    return destination


def _is_path_protected(path: Path, protected: set[Path]) -> bool:
    """Return True if ``path`` itself is a protected deletion target or inside one."""
    if not protected:
        return False
    resolved = path.resolve(strict=False)
    return any(
        resolved == target or resolved.is_relative_to(target) for target in protected
    )


def _contains_protected_path(path: Path, protected: set[Path]) -> bool:
    """Return True if any protected deletion target lies strictly inside ``path``."""
    if not protected:
        return False
    resolved = path.resolve(strict=False)
    return any(
        target != resolved and target.is_relative_to(resolved) for target in protected
    )


def _parse_int_id(name: str) -> int | None:
    try:
        value = int(name)
    except ValueError:
        return None
    return value if str(value) == name and value >= 0 else None


def _unique_owner(
    owners_map: dict[int, set[str]], item_id: int
) -> tuple[str | None, bool]:
    """Return ``(owner_profile_id, is_ambiguous)`` for a numeric legacy entry."""
    owners = owners_map.get(item_id)
    if not owners:
        return None, False
    if len(owners) == 1:
        return next(iter(owners)), False
    return None, True


def _repoint_project_memory_symlinks(
    data_dir: Path, project_dir: Path, profile_root: Path
) -> None:
    """Update legacy project.md symlinks inside one migrated project directory."""
    if not _is_safe_destination_dir(project_dir, profile_root):
        return
    chats_dir = project_dir / "chats"
    if not chats_dir.is_dir() or not _is_safe_destination_dir(chats_dir, profile_root):
        return
    legacy_target = data_dir / "projects" / project_dir.name / "memory.md"
    legacy_resolved = legacy_target.resolve(strict=False)
    new_target = project_dir / "memory.md"
    try:
        for chat_dir in chats_dir.iterdir():
            memory_dir = chat_dir / "workspace" / "memory"
            if not _is_safe_destination_dir(memory_dir, profile_root):
                continue
            link = memory_dir / "project.md"
            if not link.is_symlink():
                continue
            try:
                raw_target = link.readlink()
                if raw_target == legacy_target or raw_target == legacy_resolved:
                    link.unlink()
                    link.symlink_to(new_target)
            except OSError:
                continue
    except OSError:
        pass


def _is_safe_destination_dir(target_dir: Path, profile_root: Path) -> bool:
    """Return True if ``profile_root`` and ``target_dir`` have no symlink components and stay inside ``profile_root``."""
    if profile_root.is_symlink():
        return False
    if profile_root.exists() and not profile_root.is_dir():
        return False
    try:
        rel = target_dir.relative_to(profile_root)
    except ValueError:
        return False
    current = profile_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
        if current.exists() and not current.is_dir():
            return False
    resolved_root = profile_root.resolve(strict=False)
    return target_dir.resolve(strict=False).is_relative_to(resolved_root)


def _migrate_dir_preserving_protected(
    source_dir: Path,
    target_dir: Path,
    *,
    profile_root: Path,
    protected: set[Path],
    stats: dict[str, int],
) -> bool:
    """Recursively migrate non-protected entries of ``source_dir`` into ``target_dir``."""
    had_error = False
    if not _is_safe_destination_dir(target_dir, profile_root):
        stats["skipped_conflict"] += 1
        log.warning(
            "legacy subtree migration skipped due to unsafe or conflicting destination: %s",
            target_dir,
        )
        return False

    try:
        children = sorted(source_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        log.warning("legacy subtree scan failed (%s): %s", source_dir, exc)
        return True

    for child in children:
        if _is_path_protected(child, protected):
            stats["skipped_protected"] += 1
            continue
        dest = target_dir / child.name
        if child.is_dir() and not child.is_symlink() and _contains_protected_path(
            child, protected
        ):
            child_err = _migrate_dir_preserving_protected(
                child,
                dest,
                profile_root=profile_root,
                protected=protected,
                stats=stats,
            )
            had_error = had_error or child_err
            continue
        if dest.exists() or dest.is_symlink():
            stats["skipped_conflict"] += 1
            continue
        if not _is_safe_destination_dir(dest.parent, profile_root):
            stats["skipped_conflict"] += 1
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(child), str(dest))
            stats["moved"] += 1
        except OSError as exc:
            log.warning(
                "legacy entry migration failed (%s -> %s): %s",
                child,
                dest,
                exc,
            )
            had_error = True

    try:
        if not any(source_dir.iterdir()):
            source_dir.rmdir()
    except OSError:
        pass
    return had_error


def _load_and_persist_ambiguous_entries(
    data_dir: Path,
    *,
    legacy_chats: Path,
    legacy_projects: Path,
    legacy_cache_workspaces: Path,
    chat_owners: dict[int, set[str]],
    project_owners: dict[int, set[str]],
) -> set[tuple[str, int]]:
    """Discover and durably persist ambiguous legacy entries before any moves.

    Raises ``RuntimeError`` if the marker cannot be read, scanned, or persisted
    so startup fails closed rather than risking cross-profile exposure on a
    later boot.
    """
    ambiguous_path = data_dir / _MIGRATION_AMBIGUOUS_FILE
    persisted: set[tuple[str, int]] = set()
    if ambiguous_path.exists():
        try:
            raw = json.loads(ambiguous_path.read_text())
            if not isinstance(raw, dict):
                raise ValueError("expected JSON object")
            for kind in ("chat", "project", "cache"):
                items = raw.get(kind, [])
                if not isinstance(items, list):
                    raise ValueError(f"expected list for {kind}")
                for item in items:
                    if isinstance(item, int) and not isinstance(item, bool):
                        persisted.add((kind, item))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Failed to read legacy workspace ambiguous marker {ambiguous_path}: {exc}"
            ) from exc

    discovered = set(persisted)
    scans = (
        ("chat", legacy_chats, chat_owners),
        ("project", legacy_projects, project_owners),
        ("cache", legacy_cache_workspaces, chat_owners),
    )
    for kind, root, owners_map in scans:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError as exc:
            raise RuntimeError(
                f"Failed to scan legacy {kind} root {root}: {exc}"
            ) from exc
        for entry in entries:
            item_id = _parse_int_id(entry.name)
            if item_id is None:
                continue
            _, is_ambiguous = _unique_owner(owners_map, item_id)
            if is_ambiguous:
                discovered.add((kind, item_id))

    if discovered != persisted:
        payload = {
            kind: sorted(item_id for k, item_id in discovered if k == kind)
            for kind in ("chat", "project", "cache")
        }
        try:
            ambiguous_path.parent.mkdir(parents=True, exist_ok=True)
            pending = ambiguous_path.with_name(f"{ambiguous_path.name}.pending")
            pending.write_text(json.dumps(payload, indent=2) + "\n")
            pending.replace(ambiguous_path)
        except OSError as exc:
            raise RuntimeError(
                f"Failed to persist legacy workspace ambiguous marker {ambiguous_path}: {exc}"
            ) from exc

    return discovered


def migrate_legacy_workspace_dirs(
    *,
    chat_owners: dict[int, set[str]],
    project_owners: dict[int, set[str]],
    protected_paths: Iterable[Path | str] = (),
) -> dict[str, int]:
    """Move pre-profile chat, project, and cache workspaces into owning profiles.

    Older releases stored every profile's chats and projects under the
    sandbox-wide ``<data_dir>/chats``, ``<data_dir>/projects``, and
    ``<cache_dir>/workspaces`` roots, where auto-increment IDs collided across
    profiles.

    Each legacy entry is matched against the per-profile databases:
    - Colliding entries (present in multiple profiles) are durably persisted
      before any move begins (raising on persistence failure so startup fails
      closed) and left unclaimed across all retries.
    - Unambiguous entries (present in exactly one profile DB) move into that
      profile's durable storage (legacy cache workspaces move directly into
      ``<profile_dir>/chats/<chat_id>/workspace`` so deleting a profile removes
      them cleanly).
    - Paths referenced by queued durable deletion operations (``protected_paths``)
      remain in place at any depth so the deletion worker unlinks them at their
      persisted locators.
    - Existing destination entries and symlink destinations are never
      overwritten or traversed.
    """
    stats = {
        "moved": 0,
        "skipped_ambiguous": 0,
        "skipped_protected": 0,
        "skipped_conflict": 0,
    }
    data_dir = app_dirs.get_data_dir()
    cache_dir = app_dirs.get_cache_dir()
    done_path = data_dir / _MIGRATION_DONE_FILE
    if done_path.exists():
        return stats

    legacy_chats = data_dir / "chats"
    legacy_projects = data_dir / "projects"
    legacy_cache_workspaces = cache_dir / "workspaces"
    if not any(
        root.is_dir()
        for root in (legacy_chats, legacy_projects, legacy_cache_workspaces)
    ):
        return stats

    ambiguous_entries = _load_and_persist_ambiguous_entries(
        data_dir,
        legacy_chats=legacy_chats,
        legacy_projects=legacy_projects,
        legacy_cache_workspaces=legacy_cache_workspaces,
        chat_owners=chat_owners,
        project_owners=project_owners,
    )

    protected = {Path(p).resolve(strict=False) for p in protected_paths if p}
    had_error = False

    # 1. Legacy standalone chat workspaces: <data_dir>/chats/<chat_id>
    if legacy_chats.is_dir():
        try:
            chat_entries = sorted(legacy_chats.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            log.warning("legacy chat workspace scan failed: %s", exc)
            chat_entries = []
            had_error = True
        for child in chat_entries:
            cid = _parse_int_id(child.name)
            if cid is None:
                continue
            if _is_path_protected(child, protected) or _contains_protected_path(
                child, protected
            ):
                stats["skipped_protected"] += 1
                continue
            owner, ambiguous = _unique_owner(chat_owners, cid)
            if ambiguous or ("chat", cid) in ambiguous_entries:
                stats["skipped_ambiguous"] += 1
                log.warning(
                    "legacy chat workspace left unclaimed due to cross-profile ID collision",
                    chat_id=cid,
                )
                continue
            if owner is None:
                continue
            profile_root = app_dirs.get_profile_dir(profile_id=owner)
            dest = get_chat_root(cid, profile_id=owner)
            if (
                dest.exists()
                or dest.is_symlink()
                or not _is_safe_destination_dir(dest.parent, profile_root)
            ):
                stats["skipped_conflict"] += 1
                log.warning(
                    "legacy chat workspace migration skipped due to destination conflict",
                    chat_id=cid,
                    profile=owner,
                )
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(child), str(dest))
                stats["moved"] += 1
            except OSError as exc:
                log.warning(
                    "legacy chat workspace migration failed (%s -> %s): %s",
                    child,
                    dest,
                    exc,
                )
                had_error = True
        try:
            if not any(legacy_chats.iterdir()):
                legacy_chats.rmdir()
        except OSError:
            pass

    # 2. Legacy project directories: <data_dir>/projects/<project_id>
    if legacy_projects.is_dir():
        migrated_project_dirs: list[tuple[Path, Path]] = []
        try:
            project_entries = sorted(legacy_projects.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            log.warning("legacy project workspace scan failed: %s", exc)
            project_entries = []
            had_error = True
        for project_dir in project_entries:
            pid_int = _parse_int_id(project_dir.name)
            if pid_int is None or not project_dir.is_dir():
                continue
            if _is_path_protected(project_dir, protected):
                stats["skipped_protected"] += 1
                continue
            owner, ambiguous = _unique_owner(project_owners, pid_int)
            if ambiguous or ("project", pid_int) in ambiguous_entries:
                stats["skipped_ambiguous"] += 1
                log.warning(
                    "legacy project directory left unclaimed due to cross-profile ID collision",
                    project_id=pid_int,
                )
                continue
            if owner is None:
                continue
            profile_root = app_dirs.get_profile_dir(profile_id=owner)
            dest = get_project_root(pid_int, profile_id=owner)
            if _contains_protected_path(project_dir, protected):
                partial_err = _migrate_dir_preserving_protected(
                    project_dir,
                    dest,
                    profile_root=profile_root,
                    protected=protected,
                    stats=stats,
                )
                had_error = had_error or partial_err
                if _is_safe_destination_dir(dest, profile_root) and dest.is_dir():
                    migrated_project_dirs.append((dest, profile_root))
                continue
            if (
                dest.exists()
                or dest.is_symlink()
                or not _is_safe_destination_dir(dest.parent, profile_root)
            ):
                stats["skipped_conflict"] += 1
                log.warning(
                    "legacy project migration skipped due to destination conflict",
                    project_id=pid_int,
                    profile=owner,
                )
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(project_dir), str(dest))
                stats["moved"] += 1
                migrated_project_dirs.append((dest, profile_root))
            except OSError as exc:
                log.warning(
                    "legacy project migration failed (%s -> %s): %s",
                    project_dir,
                    dest,
                    exc,
                )
                had_error = True
        for migrated_dir, owner_root in migrated_project_dirs:
            _repoint_project_memory_symlinks(data_dir, migrated_dir, owner_root)
        try:
            if not any(legacy_projects.iterdir()):
                legacy_projects.rmdir()
        except OSError:
            pass

    # 3. Legacy cache workspaces: <cache_dir>/workspaces/<chat_id>
    # Migrate directly into durable <profile_dir>/chats/<chat_id>/workspace so
    # deleting the owning profile removes all unopened legacy workspaces too.
    if legacy_cache_workspaces.is_dir():
        try:
            cache_entries = sorted(
                legacy_cache_workspaces.iterdir(), key=lambda p: p.name
            )
        except OSError as exc:
            log.warning("legacy cache workspace scan failed: %s", exc)
            cache_entries = []
            had_error = True
        for child in cache_entries:
            cid = _parse_int_id(child.name)
            if cid is None:
                continue
            if _is_path_protected(child, protected) or _contains_protected_path(
                child, protected
            ):
                stats["skipped_protected"] += 1
                continue
            owner, ambiguous = _unique_owner(chat_owners, cid)
            if ambiguous or ("cache", cid) in ambiguous_entries:
                stats["skipped_ambiguous"] += 1
                log.warning(
                    "legacy cache workspace left unclaimed due to cross-profile ID collision",
                    chat_id=cid,
                )
                continue
            if owner is None:
                continue
            profile_root = app_dirs.get_profile_dir(profile_id=owner)
            dest = get_chat_workspace_dir(cid, profile_id=owner)
            if (
                dest.exists()
                or dest.is_symlink()
                or not _is_safe_destination_dir(dest.parent, profile_root)
            ):
                stats["skipped_conflict"] += 1
                log.warning(
                    "legacy cache workspace migration skipped due to destination conflict",
                    chat_id=cid,
                    profile=owner,
                )
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(child), str(dest))
                stats["moved"] += 1
            except OSError as exc:
                log.warning(
                    "legacy cache workspace migration failed (%s -> %s): %s",
                    child,
                    dest,
                    exc,
                )
                had_error = True
        try:
            if not any(legacy_cache_workspaces.iterdir()):
                legacy_cache_workspaces.rmdir()
        except OSError:
            pass

    if not had_error:
        try:
            done_path.parent.mkdir(parents=True, exist_ok=True)
            pending = done_path.with_name(f"{done_path.name}.pending")
            pending.write_text("done\n")
            pending.replace(done_path)
        except OSError as exc:
            log.warning("could not persist legacy workspace migration marker: %s", exc)

    return stats
