"""One-time privacy upgrade sweep (Phase 3 / Item 18) for existing installs.

Phases 1 and 2 closed ongoing privacy leaks for new permanent deletions.
Existing installs that already had pre-upgrade deletions can still retain
historical residue on disk and in SQLite databases (freed pages, pre-migration
snapshots, legacy Fluent disk caches, orphaned stacks/workspaces/receipts/
uploads, historical migration payloads, and orphaned DB rows).

This module runs a crash-safe, idempotent, versioned one-time sweep:
- Per-profile marker ``privacy_upgrade_sweep_v1`` stored in each profile DB's
  ``_meta`` table, written ONLY after all per-profile cleanup and ``VACUUM``
  complete (together with a ``deletion_epoch`` bump so offline clients
  reconcile their surgical caches on next connect).
- Install-level marker ``privacy_upgrade_sweep_v1.json`` stored in
  ``<data_dir>``, written ONLY after global/shared cache and legacy-path
  cleanup succeeds.

Safety invariants:
- NEVER deletes live or in-Trash ``media_items`` / ``assets``.
- NEVER deletes active chats or surviving chat transcripts.
- NEVER deletes active ``WorkingDocument`` stacks.
- NEVER deletes active ``generation_jobs``.
- NEVER modifies ``config.yaml`` or user settings.
- NEVER logs prompts, media metadata, raw user paths, or cross-profile data.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any, Iterable, Optional

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app_dirs
from core.logging import get_logger
from core.profile_context import ProfileScope
from database import (
    Asset,
    AssetRevision,
    Chat,
    ChatItem,
    DatabaseMeta,
    Flow,
    GenerationJob,
    LLMTrace,
    ManagedArtifact,
    MediaAction,
    MediaItem,
    MediaThumbnailCache,
    PostProcessingChainRun,
    Project,
    StorageObject,
    ToolState,
    WorkingDocument,
    WorkspaceDoc,
    WorkspaceMigration,
)
from database_registry import get_database_registry
from deletion_epoch import bump_deletion_epoch
from utils.sql_chunks import sql_in_chunks

log = get_logger(__name__)

PRIVACY_SWEEP_META_KEY = "privacy_upgrade_sweep_v1"
PRIVACY_SWEEP_VERSION = 1
INSTALL_SWEEP_MARKER_FILENAME = "privacy_upgrade_sweep_v1.json"

_ACTIVE_JOB_STATUSES = frozenset({"queued", "assigned", "processing", "pending", "running"})
_PRE_MIGRATION_SUFFIXES = (".pre-migration", ".pre-migration-wal", ".pre-migration-shm")
_UNTRACKED_CACHE_SUBDIRS = (
    "reference-prep-cache",
    "frame-strip-cache",
    "controlnet-cache",
    "package-runs",
    "package-renders",
    "agent-vision",
)
_VISION_JPEG_EXTENSIONS = frozenset({".jpg", ".jpeg"})
# Filenames generated directly by Stimma endpoints inside upload_directory.
# Required as ownership evidence before deleting unreferenced files from a
# custom user-configured upload_directory outside app_dirs.get_uploads_dir().
_STIMMA_UPLOAD_FILENAME_RE = re.compile(
    r"^(?:mask|paint_layer|ref)_\d{8}_\d{6}_[0-9a-f]{8}\.[a-z0-9]+$",
    re.IGNORECASE,
)


@dataclass
class ProfileSweepStats:
    skipped: bool = False
    pre_migration_removed: int = 0
    fluent_cache_removed: bool = False
    orphan_stacks_removed: int = 0
    stacks_registered: int = 0
    orphan_workspaces_removed: int = 0
    workspace_migrations_scrubbed: int = 0
    workspace_docs_purged: int = 0
    orphan_chat_drafts_removed: int = 0
    workspace_blobs_removed: int = 0
    generation_jobs_removed: int = 0
    generation_jobs_scrubbed: int = 0
    chain_runs_removed: int = 0
    chain_runs_scrubbed: int = 0
    media_actions_removed: int = 0
    tool_states_scrubbed: int = 0
    llm_traces_removed: int = 0
    orphan_flows_removed: int = 0
    flow_records_scrubbed: int = 0
    flow_dbs_vacuumed: int = 0
    orphan_receipts_removed: int = 0
    profile_db_vacuumed: bool = False
    deletion_epoch: Optional[int] = None


@dataclass
class InstallSweepStats:
    skipped: bool = False
    pre_migration_removed: int = 0
    legacy_fluent_removed: bool = False
    cache_dirs_purged: int = 0
    vision_jpegs_removed: int = 0
    stale_thumbnail_cache_rows_removed: int = 0
    legacy_workspaces_removed: int = 0
    legacy_flows_removed: int = 0
    legacy_flow_dbs_scrubbed: int = 0
    legacy_equation_store_retired: bool = False
    orphan_receipts_removed: int = 0
    orphan_uploads_removed: int = 0


def _is_int_id(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _parse_positive_int(name: str) -> Optional[int]:
    try:
        value = int(name)
    except ValueError:
        return None
    return value if str(value) == name and value >= 0 else None


def _resolve_safe(path: Path | str) -> Path:
    if isinstance(path, str) and "\x00" in path:
        return Path(path)
    try:
        return Path(path).resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return Path(path)


def _is_protected(path: Path, protected: set[Path]) -> bool:
    if not protected:
        return False
    resolved = _resolve_safe(path)
    return any(
        resolved == target or resolved.is_relative_to(target) or target.is_relative_to(resolved)
        for target in protected
    )


def _iterdir_strict(directory: Path) -> list[Path]:
    """List directory entries, returning [] only when the directory does not exist."""
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        return []


def _remove_path(path: Path) -> bool:
    """Remove a file, symlink, or directory tree, propagating non-ENOENT errors."""
    if not path.exists() and not path.is_symlink():
        return False
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
            return True
        if path.is_dir():
            shutil.rmtree(path)
            return True
    except FileNotFoundError:
        return False
    return False


def _remove_empty_dir(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


def _collect_paths_under_root(value: Any, out: set[Path], root_resolved: Path) -> None:
    """Collect absolute file paths referenced inside a JSON value that lie under ``root_resolved``."""
    if isinstance(value, str):
        if value:
            p = Path(value)
            if p.is_absolute():
                resolved = _resolve_safe(p)
                if resolved.is_relative_to(root_resolved):
                    out.add(resolved)
    elif isinstance(value, dict):
        for item in value.values():
            _collect_paths_under_root(item, out, root_resolved)
    elif isinstance(value, list):
        for item in value:
            _collect_paths_under_root(item, out, root_resolved)


def _prune_dir_preserving_protected(target: Path, protected_paths: set[Path]) -> bool:
    """Remove ``target``, or prune only unprotected entries when protected files live inside it."""
    if not target.exists() and not target.is_symlink():
        return False
    if target.is_symlink() or not target.is_dir():
        if _is_protected(target, protected_paths):
            return False
        return _remove_path(target)

    target_resolved = _resolve_safe(target)
    protected_inside = {
        p
        for p in protected_paths
        if p == target_resolved or p.is_relative_to(target_resolved) or target_resolved.is_relative_to(p)
    }
    if not protected_inside:
        return _remove_path(target)
    if any(target_resolved == p or target_resolved.is_relative_to(p) for p in protected_inside):
        return False

    removed_any = False
    for child in _iterdir_strict(target):
        if _prune_dir_preserving_protected(child, protected_inside):
            removed_any = True
    _remove_empty_dir(target)
    return removed_any


def _is_profile_root(path: Path, profile_ids: Iterable[str]) -> bool:
    resolved = _resolve_safe(path)
    for pid in profile_ids:
        if _resolve_safe(app_dirs.get_profile_dir(pid)) == resolved:
            return True
    return False


def _install_marker_path() -> Path:
    return app_dirs.get_data_dir() / INSTALL_SWEEP_MARKER_FILENAME


def is_install_swept() -> bool:
    marker = _install_marker_path()
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("version") == PRIVACY_SWEEP_VERSION
    except (OSError, ValueError, TypeError):
        return False


def _write_install_marker() -> None:
    marker = _install_marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "version": PRIVACY_SWEEP_VERSION,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        },
        separators=(",", ":"),
    ) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{marker.name}.", suffix=".tmp", dir=marker.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, marker)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


async def is_profile_swept(session: AsyncSession) -> bool:
    val = await session.scalar(
        select(DatabaseMeta.value).where(DatabaseMeta.key == PRIVACY_SWEEP_META_KEY)
    )
    return val == str(PRIVACY_SWEEP_VERSION)


async def _mark_profile_swept_and_bump_epoch(session: AsyncSession) -> int:
    new_epoch = await bump_deletion_epoch(session)
    await session.execute(
        text(
            "INSERT INTO _meta (key, value) VALUES (:key, :val) "
            "ON CONFLICT(key) DO UPDATE SET value = :val"
        ),
        {"key": PRIVACY_SWEEP_META_KEY, "val": str(PRIVACY_SWEEP_VERSION)},
    )
    await session.commit()
    return new_epoch


# ---------------------------------------------------------------------------
# Disk cleanup helpers
# ---------------------------------------------------------------------------


def _remove_pre_migration_backups(directories: Iterable[Path]) -> int:
    removed = 0
    seen_dirs: set[Path] = set()
    for directory in directories:
        resolved = _resolve_safe(directory)
        if resolved in seen_dirs or not directory.is_dir():
            continue
        seen_dirs.add(resolved)
        for entry in _iterdir_strict(directory):
            if not entry.name.endswith(_PRE_MIGRATION_SUFFIXES):
                continue
            if entry.is_file() or entry.is_symlink():
                if _remove_path(entry):
                    removed += 1
    return removed


def _remove_legacy_fluent_cache(base_dir: Path, *, profile_ids: Iterable[str] = ()) -> bool:
    target = base_dir / "prompt_programs"
    if not target.exists() and not target.is_symlink():
        return False
    if profile_ids and _is_profile_root(target, profile_ids):
        return False
    return _remove_path(target)


def _scrub_partial_receipt_dir(
    receipt_dir: Path,
    protected_receipt_paths: set[Path],
) -> int:
    """Strictly remove unreferenced payloads and reconcile hashes.json/result.json.

    Propagates non-ENOENT filesystem errors and reconciles metadata against the
    surviving payload filenames on disk, so retries remain complete even if the
    unreferenced payload file was already unlinked on an earlier failed attempt.
    """
    from providers.result_receipt import atomic_json

    removed = 0
    for child in _iterdir_strict(receipt_dir):
        if child.name in ("result.json", "hashes.json"):
            continue
        child_resolved = _resolve_safe(child)
        if child_resolved in protected_receipt_paths:
            continue
        if _remove_path(child):
            removed += 1

    surviving_payloads = {
        p.name
        for p in _iterdir_strict(receipt_dir)
        if p.name not in ("result.json", "hashes.json")
    }
    if not surviving_payloads:
        _remove_path(receipt_dir)
        return removed

    hashes_path = receipt_dir / "hashes.json"
    hashes_loaded = False
    hashes_changed = False
    kept_hashes: dict[str, Any] = {}
    kept_asset_ids: set[str] = set()
    removed_asset_ids: set[str] = set()
    if hashes_path.is_file():
        raw_hashes = hashes_path.read_text(encoding="utf-8")
        try:
            parsed_hashes = json.loads(raw_hashes)
        except json.JSONDecodeError:
            parsed_hashes = None
        if isinstance(parsed_hashes, dict):
            hashes_loaded = True
            for fname, entry in parsed_hashes.items():
                asset_id = entry.get("asset_id") if isinstance(entry, dict) else None
                if fname in surviving_payloads:
                    kept_hashes[fname] = entry
                    if isinstance(asset_id, str):
                        kept_asset_ids.add(asset_id)
                else:
                    if isinstance(asset_id, str):
                        removed_asset_ids.add(asset_id)
            hashes_changed = len(kept_hashes) != len(parsed_hashes)

    # Reconcile result.json BEFORE modifying or discarding hashes.json so that
    # if reading/rewriting result.json fails (including when hashes.json would
    # become empty because only an unindexed protected payload survived), a
    # retry still has hashes.json intact to finish cleaning result.json.
    result_path = receipt_dir / "result.json"
    if result_path.is_file() and (hashes_loaded or removed_asset_ids):
        raw_result = result_path.read_text(encoding="utf-8")
        try:
            envelope = json.loads(raw_result)
        except json.JSONDecodeError:
            envelope = None
        if isinstance(envelope, dict):
            result_data = envelope.get("result")
            if isinstance(result_data, dict):
                output = result_data.get("output")
                if isinstance(output, dict) and isinstance(output.get("assets"), list):
                    orig_assets = output["assets"]
                    new_assets: list[Any] = []
                    assets_changed = False
                    for asset in orig_assets:
                        if not isinstance(asset, dict):
                            assets_changed = True
                            continue
                        aid = asset.get("asset_id")
                        if aid in removed_asset_ids or (
                            hashes_loaded and isinstance(aid, str) and aid not in kept_asset_ids
                        ):
                            assets_changed = True
                            continue
                        if isinstance(asset.get("sidecars"), list):
                            orig_sidecars = asset["sidecars"]
                            new_sidecars = [
                                sc
                                for sc in orig_sidecars
                                if not (
                                    isinstance(sc, dict)
                                    and (
                                        sc.get("asset_id") in removed_asset_ids
                                        or (
                                            hashes_loaded
                                            and sc.get("status") != "unavailable"
                                            and isinstance(sc.get("asset_id"), str)
                                            and sc.get("asset_id") not in kept_asset_ids
                                        )
                                    )
                                )
                            ]
                            if len(new_sidecars) != len(orig_sidecars):
                                asset = dict(asset)
                                asset["sidecars"] = new_sidecars
                                assets_changed = True
                        new_assets.append(asset)
                    if assets_changed:
                        output["assets"] = new_assets
                        if new_assets:
                            atomic_json(result_path, envelope)
                        else:
                            _remove_path(result_path)

    if hashes_changed:
        if kept_hashes:
            atomic_json(hashes_path, kept_hashes)
        else:
            _remove_path(hashes_path)

    return removed


def _sweep_receipts_dir(
    receipts_root: Path,
    protected_receipt_paths: set[Path],
) -> int:
    """Remove orphaned entries inside one ``.stp-receipts`` directory."""
    if not receipts_root.is_dir() or receipts_root.is_symlink():
        return 0

    removed = 0
    for entry in _iterdir_strict(receipts_root):
        entry_resolved = _resolve_safe(entry)
        if entry_resolved in protected_receipt_paths:
            continue
        if entry.is_dir() and not entry.is_symlink():
            # Check if any file inside this receipt key dir is protected.
            protected_inside = [
                p for p in protected_receipt_paths if p != entry_resolved and p.is_relative_to(entry_resolved)
            ]
            if not protected_inside:
                if _remove_path(entry):
                    removed += 1
            else:
                removed += _scrub_partial_receipt_dir(entry, protected_receipt_paths)
        else:
            if _remove_path(entry):
                removed += 1

    _remove_empty_dir(receipts_root)
    return removed


# ---------------------------------------------------------------------------
# Per-profile DB + disk sweep helpers
# ---------------------------------------------------------------------------


async def _sweep_image_stacks(
    session: AsyncSession,
    *,
    profile_id: str,
    profile_dir: Path,
    live_media_ids: set[int],
    protected_paths: set[Path],
) -> tuple[int, int]:
    """Delete orphaned ``image_stacks/<doc_id>/`` dirs and register live ones."""
    from asset_service import ensure_working_document_artifact

    stacks_root = profile_dir / "image_stacks"
    if not stacks_root.is_dir() or stacks_root.is_symlink():
        return 0, 0

    # Gather live WorkingDocuments whose owning Asset still exists (active or trashed)
    # and is not currently in the middle of permanent deletion.
    docs = list(
        await session.scalars(
            select(WorkingDocument).where(WorkingDocument.deleted_at.is_(None))
        )
    )
    assets_by_id: dict[int, Asset] = {}
    if docs:
        asset_ids = list({doc.asset_id for doc in docs})
        for chunk in sql_in_chunks(asset_ids):
            for asset in await session.scalars(select(Asset).where(Asset.id.in_(chunk))):
                assets_by_id[asset.id] = asset

    # Map asset_id -> whether it has at least one live revision pointing to live media
    asset_has_live_media: dict[int, bool] = {}
    if assets_by_id:
        for chunk in sql_in_chunks(list(assets_by_id.keys())):
            rev_rows = (
                await session.execute(
                    select(AssetRevision.asset_id, AssetRevision.primary_media_id).where(
                        AssetRevision.asset_id.in_(chunk),
                        AssetRevision.deleted_at.is_(None),
                    )
                )
            ).all()
            for asset_id, primary_media_id in rev_rows:
                if primary_media_id in live_media_ids:
                    asset_has_live_media[asset_id] = True

    live_docs_by_id: dict[int, WorkingDocument] = {}
    for doc in docs:
        asset = assets_by_id.get(doc.asset_id)
        if asset is None or asset.state == "deleting":
            continue
        # If the asset has revisions, require at least one pointing to live/trashed media.
        # (Assets without any revision rows are still preserved if the Asset exists.)
        has_any_revision = asset.current_revision_id is not None or doc.base_revision_id is not None
        if has_any_revision and not asset_has_live_media.get(asset.id, False):
            continue
        live_docs_by_id[doc.id] = doc

    removed = 0
    registered = 0
    entries = _iterdir_strict(stacks_root)

    for entry in entries:
        doc_id = _parse_positive_int(entry.name)
        if doc_id is None:
            continue
        doc = live_docs_by_id.get(doc_id)
        if doc is None:
            if _is_protected(entry, protected_paths):
                continue
            if _remove_path(entry):
                removed += 1
                # Clean up any dangling ManagedArtifact rows for this removed stack.
                await session.execute(
                    delete(ManagedArtifact).where(
                        ManagedArtifact.owner_kind == "working_document",
                        ManagedArtifact.owner_id == str(doc_id),
                        ManagedArtifact.state != "deleting",
                    )
                )
        else:
            # Ensure surviving live stack directory is tracked as ManagedArtifact.
            locator = doc.state_locator or str(entry)
            if not doc.state_locator:
                doc.state_locator = locator
            existing_art = await session.scalar(
                select(ManagedArtifact.id).where(
                    ManagedArtifact.owner_kind == "working_document",
                    ManagedArtifact.owner_id == str(doc.id),
                    ManagedArtifact.locator == locator,
                    ManagedArtifact.deleted_at.is_(None),
                )
            )
            if existing_art is None:
                await ensure_working_document_artifact(
                    session,
                    document=doc,
                    locator=locator,
                    artifact_kind="image_stack_dir",
                )
                registered += 1

    _remove_empty_dir(stacks_root)
    return removed, registered


def _sweep_profile_chat_workspaces(
    *,
    profile_id: str,
    profile_dir: Path,
    existing_chat_ids: set[int],
    project_root_paths: Iterable[str],
    protected_paths: set[Path],
) -> int:
    """Remove orphaned per-profile chat and project-scoped chat workspace dirs."""
    from agent.v2.workspace import get_chats_root, get_legacy_chat_workspaces_root
    from project_service import get_projects_root

    removed = 0

    def _prune_chat_container(container: Path) -> None:
        nonlocal removed
        if not container.is_dir() or container.is_symlink():
            return
        for child in _iterdir_strict(container):
            cid = _parse_positive_int(child.name)
            if cid is None or cid in existing_chat_ids:
                continue
            if _is_protected(child, protected_paths):
                continue
            if _remove_path(child):
                removed += 1
        _remove_empty_dir(container)

    # 1. Durable per-profile chats: <profile_dir>/chats/<chat_id>
    _prune_chat_container(get_chats_root(profile_id))

    # 2. Per-profile legacy cache workspaces: <cache_dir>/profiles/<profile_id>/workspaces/<chat_id>
    _prune_chat_container(get_legacy_chat_workspaces_root(profile_id))

    # 3. Per-profile project-scoped chats: <profile_dir>/projects/<project_id>/chats/<chat_id>
    projects_root = get_projects_root(profile_id)
    if projects_root.is_dir() and not projects_root.is_symlink():
        for pdir in _iterdir_strict(projects_root):
            if not pdir.is_dir() or pdir.is_symlink():
                continue
            _prune_chat_container(pdir / "chats")

    # 4. Any custom project.root_path strictly inside profile_dir
    profile_resolved = _resolve_safe(profile_dir)
    for raw_root in project_root_paths:
        if not raw_root:
            continue
        p_root = Path(raw_root)
        p_resolved = _resolve_safe(p_root)
        if not p_resolved.is_relative_to(profile_resolved):
            continue
        _prune_chat_container(p_root / "chats")

    return removed


async def _sweep_workspace_migrations(session: AsyncSession) -> int:
    """Scrub historical full workspace payloads from ``workspace_migrations``."""
    rows = list(await session.scalars(select(WorkspaceMigration)))
    scrubbed = 0
    for row in rows:
        changed = False
        try:
            parsed = json.loads(row.payload) if row.payload else None
        except (ValueError, TypeError):
            parsed = None

        if not (
            isinstance(parsed, dict)
            and set(parsed.keys()) <= {"meta", "doc_count"}
            and isinstance(parsed.get("meta"), dict)
            and set(parsed["meta"].keys()) <= {"kind"}
            and isinstance(parsed.get("doc_count"), int)
        ):
            safe_meta: dict[str, Any] = {}
            doc_count = 0
            if isinstance(parsed, dict):
                raw_meta = parsed.get("meta")
                if isinstance(raw_meta, dict) and isinstance(raw_meta.get("kind"), str):
                    safe_meta["kind"] = raw_meta["kind"]
                if isinstance(parsed.get("doc_count"), int):
                    doc_count = parsed["doc_count"]
                elif isinstance(parsed.get("docs"), list):
                    doc_count = len(parsed["docs"])
            elif isinstance(parsed, list):
                doc_count = len(parsed)
            row.payload = json.dumps({"meta": safe_meta, "doc_count": doc_count}, separators=(",", ":"))
            changed = True

        if row.stats:
            try:
                stats_obj = json.loads(row.stats)
            except (ValueError, TypeError):
                stats_obj = None
            if isinstance(stats_obj, dict) and stats_obj.get("dropped"):
                stats_obj["dropped"] = []
                row.stats = json.dumps(stats_obj, separators=(",", ":"))
                changed = True

        if changed:
            scrubbed += 1
    return scrubbed


async def _sweep_workspace_docs_and_blobs(
    session: AsyncSession,
    *,
    profile_id: str,
    existing_chat_ids: set[int],
) -> tuple[int, int, int]:
    """Purge expired closed tabs, orphaned chat draft docs, and unreferenced blobs."""
    import workspace_service

    # 1. Purge expired closed ToolView tabs (>5m retention) and orphaned blobs.
    purge_result = await workspace_service.purge_expired(session, profile_id)
    docs_purged = int(purge_result.get("docs", 0))
    blobs_removed = int(purge_result.get("files", 0))

    # 2. Delete orphaned chat_{chatId}_draft / chat_{chatId}_draft_* docs for deleted chats.
    orphan_drafts = 0
    all_docs = list(
        (await session.execute(select(WorkspaceDoc.namespace, WorkspaceDoc.key))).all()
    )
    orphan_pairs: list[tuple[str, str]] = []
    for namespace, key in all_docs:
        match = workspace_service._CHAT_DRAFT_KEY_RE.match(key)
        if not match:
            continue
        chat_id = int(match.group(1))
        if chat_id not in existing_chat_ids:
            orphan_pairs.append((namespace, key))

    for namespace, key in orphan_pairs:
        await session.execute(
            delete(WorkspaceDoc).where(
                WorkspaceDoc.namespace == namespace,
                WorkspaceDoc.key == key,
            )
        )
        orphan_drafts += 1

    if orphan_drafts:
        await session.flush()

    # 3. Remove any unreferenced files in workspace_blobs/ (including newly orphaned draft blobs).
    referenced: set[str] = set()
    for (value,) in (
        await session.execute(
            select(WorkspaceDoc.value).where(WorkspaceDoc.namespace == workspace_service.BLOB)
        )
    ).all():
        try:
            digest = workspace_service._blob_digest(json.loads(value)) if value else None
        except (ValueError, TypeError):
            digest = None
        if digest:
            referenced.add(digest)

    directory = workspace_service.blob_dir(profile_id)
    if directory.is_dir() and not directory.is_symlink():
        for path in _iterdir_strict(directory):
            if path.name.startswith("."):
                continue
            if path.name not in referenced:
                if _remove_path(path):
                    blobs_removed += 1

    return docs_purged, orphan_drafts, blobs_removed


_DICT_ID_KEYS: tuple[str, ...] = ("media_id", "mediaId", "id")
_DICT_PATH_KEYS: tuple[str, ...] = ("path", "file_path", "source_path")


def _is_valid_path_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val) and "\x00" not in val


def _is_orphan_managed_path(
    val: str,
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
) -> bool:
    """Return True if ``val`` points to a missing file inside a Stimma-managed root."""
    if not _is_valid_path_str(val) or val in live_media_paths:
        return False
    p = Path(val)
    if not p.is_absolute():
        return False
    resolved = _resolve_safe(p)
    if str(resolved) in live_media_paths:
        return False
    if not any(resolved.is_relative_to(root) for root in managed_roots):
        return False
    try:
        return not p.exists()
    except (OSError, ValueError):
        return False


_IMAGE_POSITIONAL_COMPANIONS: tuple[str, ...] = (
    "_original_input_paths",
    "_input_preprocessors",
    "_input_preprocessor_params",
    "_input_paint_layers",
    "_input_extend_padding",
    "_input_extend_bg_colors",
    "_input_scales",
    "_input_flips",
    "_input_crops",
)

# (id_key, path_key, positional_companion_keys, ids_can_be_positional)
# Note: input_audio_media_ids is built via `.filter(Boolean)` in the frontend
# payload builder (compact, never positional), whereas input_media_ids and
# input_video_media_ids are positional when their length matches the paths list.
_INPUT_GROUPS: tuple[tuple[str, str, tuple[str, ...], bool], ...] = (
    ("input_media_ids", "input_images", _IMAGE_POSITIONAL_COMPANIONS, True),
    ("input_video_media_ids", "input_videos", (), True),
    ("input_audio_media_ids", "input_audios", (), False),
)


def _is_missing_nonlive_abs_path(val: str, live_media_paths: set[str]) -> bool:
    """Return True if ``val`` is an absolute path that is neither live nor on disk."""
    if not _is_valid_path_str(val) or val in live_media_paths:
        return False
    p = Path(val)
    if not p.is_absolute():
        return False
    if str(_resolve_safe(p)) in live_media_paths:
        return False
    try:
        return not p.exists()
    except (OSError, ValueError):
        return False


def _parse_id_value(val: Any) -> Optional[int]:
    if _is_int_id(val):
        return val
    if isinstance(val, str):
        return _parse_positive_int(val)
    return None


def _classify_input_ref(
    entry: Any,
    live_media_ids: set[int],
    live_media_paths: set[str],
) -> tuple[bool, bool, bool]:
    """Classify an input ref into ``(has_live_id, has_live_path, has_deleted_id)``."""
    if _is_int_id(entry):
        return (entry in live_media_ids, False, entry not in live_media_ids)
    if isinstance(entry, str):
        if not _is_valid_path_str(entry):
            return (False, False, False)
        parsed_int = _parse_positive_int(entry)
        if parsed_int is not None:
            return (parsed_int in live_media_ids, False, parsed_int not in live_media_ids)
        is_live_path = entry in live_media_paths or str(_resolve_safe(entry)) in live_media_paths
        return (False, is_live_path, False)
    if isinstance(entry, dict):
        has_live_id = False
        has_live_path = False
        has_deleted_id = False
        for key in _DICT_ID_KEYS:
            mid = _parse_id_value(entry.get(key))
            if mid is not None:
                if mid in live_media_ids:
                    has_live_id = True
                else:
                    has_deleted_id = True
        for key in _DICT_PATH_KEYS:
            val = entry.get(key)
            if not _is_valid_path_str(val):
                continue
            parsed_int = _parse_positive_int(val)
            if parsed_int is not None:
                if parsed_int in live_media_ids:
                    has_live_id = True
                else:
                    has_deleted_id = True
            elif val in live_media_paths or str(_resolve_safe(val)) in live_media_paths:
                has_live_path = True
        return (has_live_id, has_live_path, has_deleted_id)
    return (False, False, False)


def _has_prepared_path_component(entry: Any) -> bool:
    """Return True if entry carries a non-numeric filesystem path string."""
    if isinstance(entry, str):
        return _is_valid_path_str(entry) and _parse_positive_int(entry) is None
    if isinstance(entry, dict):
        for key in _DICT_PATH_KEYS:
            val = entry.get(key)
            if _is_valid_path_str(val) and _parse_positive_int(val) is None:
                return True
    return False


def _scrub_retained_input_ref(
    entry: Any,
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
) -> tuple[bool, bool]:
    """Scrub deleted ID or orphan managed-path fields inside a retained dict ref.

    Returns ``(changed, scrubbed_deleted_id)``.
    """
    if not isinstance(entry, dict):
        return (False, False)
    changed = False
    scrubbed_deleted_id = False
    for key in _DICT_ID_KEYS:
        mid = _parse_id_value(entry.get(key))
        if mid is not None and mid not in live_media_ids:
            entry[key] = None
            changed = True
            scrubbed_deleted_id = True
    for key in _DICT_PATH_KEYS:
        val = entry.get(key)
        if not _is_valid_path_str(val):
            continue
        parsed_int = _parse_positive_int(val)
        if parsed_int is not None:
            if parsed_int not in live_media_ids:
                entry[key] = None
                changed = True
                scrubbed_deleted_id = True
        elif _is_orphan_managed_path(val, live_media_paths, managed_roots):
            entry[key] = None
            changed = True
    return (changed, scrubbed_deleted_id)


def _collect_hashes_from_input_ref(
    entry: Any,
    live_media_ids: set[int],
    path_map: dict[str, str],
    id_map: dict[int, str],
    id_to_path: dict[int, str],
    file_hash_cache: Optional[dict[str, Optional[str]]],
    allowed_hashes: set[str],
) -> tuple[bool, bool]:
    """Resolve supported input ref forms (int ID, numeric string ID, dict, path)
    into allowed content hashes.

    Returns ``(has_path_evidence, has_live_id)``.
    """

    def _add_id_hash(mid: int) -> bool:
        if mid not in live_media_ids:
            return False
        if mid in id_map:
            allowed_hashes.add(id_map[mid])
        elif mid in id_to_path and _is_valid_path_str(id_to_path[mid]):
            disk_hash = _sha256_file(Path(id_to_path[mid]), file_hash_cache)
            if disk_hash:
                allowed_hashes.add(disk_hash)
        return True

    def _add_path_hash(path_str: str) -> None:
        if not _is_valid_path_str(path_str):
            return
        if path_str in path_map:
            allowed_hashes.add(path_map[path_str])
        resolved_str = str(_resolve_safe(path_str))
        if resolved_str in path_map:
            allowed_hashes.add(path_map[resolved_str])
        disk_hash = _sha256_file(Path(path_str), file_hash_cache)
        if disk_hash:
            allowed_hashes.add(disk_hash)

    if _is_int_id(entry):
        return (False, _add_id_hash(entry))
    if isinstance(entry, str):
        if not _is_valid_path_str(entry):
            return (False, False)
        parsed_int = _parse_positive_int(entry)
        if parsed_int is not None:
            return (False, _add_id_hash(parsed_int))
        _add_path_hash(entry)
        return (True, False)
    if isinstance(entry, dict):
        has_path = False
        has_live_id = False
        for key in _DICT_ID_KEYS:
            mid = _parse_id_value(entry.get(key))
            if mid is not None and _add_id_hash(mid):
                has_live_id = True
        for key in _DICT_PATH_KEYS:
            val = entry.get(key)
            if not _is_valid_path_str(val):
                continue
            parsed_path_int = _parse_positive_int(val)
            if parsed_path_int is not None:
                if _add_id_hash(parsed_path_int):
                    has_live_id = True
            else:
                has_path = True
                _add_path_hash(val)
        return (has_path, has_live_id)
    return (False, False)


def _is_orphan_input_slot_entry(
    entry: Any,
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
    *,
    allow_missing_unmanaged: bool = False,
    ignore_deleted_ids: bool = False,
) -> bool:
    if _is_int_id(entry):
        return False if ignore_deleted_ids else entry not in live_media_ids
    if isinstance(entry, str):
        if not _is_valid_path_str(entry):
            return False
        parsed_int = _parse_positive_int(entry)
        if parsed_int is not None:
            return False if ignore_deleted_ids else parsed_int not in live_media_ids
        if _is_orphan_managed_path(entry, live_media_paths, managed_roots):
            return True
        if allow_missing_unmanaged and _is_missing_nonlive_abs_path(entry, live_media_paths):
            return True
        return False
    if isinstance(entry, dict):
        if not ignore_deleted_ids:
            for key in _DICT_ID_KEYS:
                mid = _parse_id_value(entry.get(key))
                if mid is not None and mid not in live_media_ids:
                    return True
        for key in _DICT_PATH_KEYS:
            val = entry.get(key)
            if not _is_valid_path_str(val):
                continue
            parsed_path_int = _parse_positive_int(val)
            if parsed_path_int is not None:
                if not ignore_deleted_ids and parsed_path_int not in live_media_ids:
                    return True
                continue
            if _is_orphan_managed_path(val, live_media_paths, managed_roots):
                return True
            if allow_missing_unmanaged and _is_missing_nonlive_abs_path(val, live_media_paths):
                return True
    return False


def _sha256_file(path: Path, cache: Optional[dict[str, Optional[str]]] = None) -> Optional[str]:
    key = str(path)
    if not key or "\x00" in key:
        return None
    if cache is not None and key in cache:
        return cache[key]
    digest_hex: Optional[str] = None
    try:
        if path.is_file():
            h = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    h.update(chunk)
            digest_hex = h.hexdigest()
    except (OSError, ValueError, RuntimeError):
        digest_hex = None
    if cache is not None:
        cache[key] = digest_hex
    return digest_hex


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _compute_unsettled_batch_ids(
    jobs: Iterable[Any],
    *,
    now: Optional[datetime] = None,
) -> set[str]:
    """Return batch_ids that have not yet met generation_queue's settlement criteria.

    Matches ``generation_queue.purge_failed_and_cancelled_jobs``:
    - Any active sibling (queued/assigned/processing), OR
    - At least one row has ``batch_total`` and ``terminal_count < max(batch_total)``, OR
    - Legacy batch with every ``batch_total`` null and newest timestamp within
      ``FAILED_JOB_RETENTION`` (or missing timestamps).
    """
    from generation_queue import FAILED_JOB_RETENTION

    current = _naive_utc(now) if now is not None else datetime.utcnow()
    failed_cutoff = current - FAILED_JOB_RETENTION

    by_batch: dict[str, list[Any]] = {}
    for job in jobs:
        bid = getattr(job, "batch_id", None)
        if bid:
            by_batch.setdefault(bid, []).append(job)

    unsettled: set[str] = set()
    for bid, bj in by_batch.items():
        if any(getattr(j, "status", None) in _ACTIVE_JOB_STATUSES for j in bj):
            unsettled.add(bid)
            continue
        totals = [
            getattr(j, "batch_total", None)
            for j in bj
            if getattr(j, "batch_total", None) is not None
        ]
        if totals:
            expected_total = max(totals)
            terminal_count = sum(
                1
                for j in bj
                if getattr(j, "status", None) in ("completed", "failed", "cancelled")
            )
            if terminal_count < expected_total:
                unsettled.add(bid)
        else:
            timestamps = [
                _naive_utc(ts)
                for j in bj
                for ts in (getattr(j, "completed_at", None) or getattr(j, "created_at", None),)
                if ts is not None
            ]
            if not timestamps or max(timestamps) > failed_cutoff:
                unsettled.add(bid)
    return unsettled


def _is_retryable_or_active_job(job: Any, unsettled_batch_ids: set[str]) -> bool:
    """True for active jobs and retryable failed/cancelled siblings in unsettled batches."""
    status = getattr(job, "status", None)
    if status in _ACTIVE_JOB_STATUSES:
        return True
    bid = getattr(job, "batch_id", None)
    return bool(bid and bid in unsettled_batch_ids and status in ("failed", "cancelled"))


def _scrub_orphan_job_params(
    obj: Any,
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
    live_media_hashes: Optional[set[str]] = None,
    live_media_path_to_hash: Optional[dict[str, str]] = None,
    live_media_id_to_hash: Optional[dict[int, str]] = None,
    file_hash_cache: Optional[dict[str, Optional[str]]] = None,
    live_media_id_to_path: Optional[dict[int, str]] = None,
) -> bool:
    """Scrub references to deleted media IDs/paths inside GenerationJob.parameters."""
    changed = False
    if isinstance(obj, dict):
        handled_keys: set[str] = set()

        for id_key, path_key, companion_keys, ids_can_be_positional in _INPUT_GROUPS:
            ids_val = obj.get(id_key)
            paths_val = obj.get(path_key)
            has_ids_list = isinstance(ids_val, list)
            has_paths_list = isinstance(paths_val, list)
            if not has_ids_list and not has_paths_list:
                continue

            for gk in (id_key, path_key, *companion_keys):
                if gk in obj and isinstance(obj[gk], list):
                    handled_keys.add(gk)
            if path_key == "input_images" and isinstance(obj.get("_original_input_hashes"), list):
                handled_keys.add("_original_input_hashes")

            is_positional_ids = (
                ids_can_be_positional
                and has_ids_list
                and (not has_paths_list or len(ids_val) == len(paths_val))
            )

            had_deleted_id = (
                has_ids_list
                and any(_is_int_id(v) and v not in live_media_ids for v in ids_val)
            )
            bad_indices: set[int] = set()
            nulled_id_indices: set[int] = set()

            if is_positional_ids:
                slot_count = len(paths_val) if has_paths_list else len(ids_val)
                orig_list = (
                    obj.get("_original_input_paths")
                    if "_original_input_paths" in companion_keys
                    else None
                )
                for idx in range(slot_count):
                    path_entry = paths_val[idx] if has_paths_list and idx < len(paths_val) else None
                    orig_entry = (
                        orig_list[idx]
                        if isinstance(orig_list, list) and idx < len(orig_list)
                        else None
                    )
                    path_live_id, path_live_path, path_deleted_id = _classify_input_ref(
                        path_entry, live_media_ids, live_media_paths
                    )
                    orig_live_id, orig_live_path, _ = _classify_input_ref(
                        orig_entry, live_media_ids, live_media_paths
                    )
                    path_is_live = path_live_id or path_live_path
                    orig_is_live = orig_live_id or orig_live_path
                    slot_is_live = path_is_live or orig_is_live
                    if (
                        idx < len(ids_val)
                        and _is_int_id(ids_val[idx])
                        and ids_val[idx] not in live_media_ids
                    ):
                        if not slot_is_live:
                            bad_indices.add(idx)
                            continue
                        # Surviving slot backed by a live prepared or original reference
                        # must still clear its deleted ID.
                        nulled_id_indices.add(idx)
                    if (
                        has_paths_list
                        and idx < len(paths_val)
                        and not path_is_live
                        and _is_orphan_input_slot_entry(
                            path_entry,
                            live_media_ids,
                            live_media_paths,
                            managed_roots,
                            allow_missing_unmanaged=(had_deleted_id or path_deleted_id),
                            ignore_deleted_ids=(
                                orig_is_live
                                and isinstance(path_entry, dict)
                                and _has_prepared_path_component(path_entry)
                            ),
                        )
                    ):
                        bad_indices.add(idx)
                        continue
                    if (
                        orig_entry is not None
                        and not orig_is_live
                        and _is_orphan_input_slot_entry(
                            orig_entry,
                            live_media_ids,
                            live_media_paths,
                            managed_roots,
                            allow_missing_unmanaged=had_deleted_id,
                        )
                    ):
                        bad_indices.add(idx)

                surviving_nulled = nulled_id_indices - bad_indices
                if surviving_nulled:
                    ids_copy = list(ids_val)
                    for idx in surviving_nulled:
                        ids_copy[idx] = None
                    obj[id_key] = ids_copy
                    changed = True

                if bad_indices:
                    for gk in (id_key, path_key, *companion_keys):
                        if isinstance(obj.get(gk), list):
                            obj[gk] = [item for idx, item in enumerate(obj[gk]) if idx not in bad_indices]
                    changed = True
            else:
                # Compact (non-positional) ID list: filter deleted IDs independently
                # and determine removed path slots strictly from path/entry evidence
                # so unindexed live paths are never dropped by index mismatch.
                if has_ids_list:
                    filtered_ids = [
                        v for v in ids_val if not (_is_int_id(v) and v not in live_media_ids)
                    ]
                    if filtered_ids != ids_val:
                        obj[id_key] = filtered_ids
                        changed = True

                if has_paths_list:
                    orig_list = (
                        obj.get("_original_input_paths")
                        if "_original_input_paths" in companion_keys
                        else None
                    )
                    for idx, path_entry in enumerate(paths_val):
                        orig_entry = (
                            orig_list[idx]
                            if isinstance(orig_list, list) and idx < len(orig_list)
                            else None
                        )
                        path_live_id, path_live_path, path_deleted_id = _classify_input_ref(
                            path_entry, live_media_ids, live_media_paths
                        )
                        orig_live_id, orig_live_path, _ = _classify_input_ref(
                            orig_entry, live_media_ids, live_media_paths
                        )
                        path_is_live = path_live_id or path_live_path
                        orig_is_live = orig_live_id or orig_live_path
                        if (
                            not path_is_live
                            and _is_orphan_input_slot_entry(
                                path_entry,
                                live_media_ids,
                                live_media_paths,
                                managed_roots,
                                allow_missing_unmanaged=(had_deleted_id or path_deleted_id),
                                ignore_deleted_ids=(
                                    orig_is_live
                                    and isinstance(path_entry, dict)
                                    and _has_prepared_path_component(path_entry)
                                ),
                            )
                        ):
                            bad_indices.add(idx)
                            continue
                        if (
                            orig_entry is not None
                            and not orig_is_live
                            and _is_orphan_input_slot_entry(
                                orig_entry,
                                live_media_ids,
                                live_media_paths,
                                managed_roots,
                                allow_missing_unmanaged=had_deleted_id,
                            )
                        ):
                            bad_indices.add(idx)

                    if bad_indices:
                        for gk in (path_key, *companion_keys):
                            if isinstance(obj.get(gk), list):
                                obj[gk] = [item for idx, item in enumerate(obj[gk]) if idx not in bad_indices]
                        changed = True

            # Scrub deleted ID/path components from any retained dict refs (both
            # prepared/input entries and _original_input_paths) so mixed live+deleted
            # refs never retain deleted media IDs or orphan managed paths.
            scrubbed_retained_ref = False
            surviving_origs = (
                obj.get("_original_input_paths")
                if "_original_input_paths" in companion_keys and isinstance(obj.get("_original_input_paths"), list)
                else None
            )
            if surviving_origs is not None:
                for orig_item in surviving_origs:
                    ref_changed, _ = _scrub_retained_input_ref(
                        orig_item,
                        live_media_ids,
                        live_media_paths,
                        managed_roots,
                    )
                    if ref_changed:
                        changed = True
                        scrubbed_retained_ref = True
            surviving_paths = obj.get(path_key) if isinstance(obj.get(path_key), list) else None
            if surviving_paths is not None:
                for path_item in surviving_paths:
                    ref_changed, _ = _scrub_retained_input_ref(
                        path_item,
                        live_media_ids,
                        live_media_paths,
                        managed_roots,
                    )
                    if ref_changed:
                        changed = True
                        scrubbed_retained_ref = True

            # Scrub dangling paint-layer paths on surviving image slots without dropping the slot.
            if path_key == "input_images" and isinstance(obj.get("_input_paint_layers"), list):
                new_layers = []
                layers_changed = False
                for layer in obj["_input_paint_layers"]:
                    if isinstance(layer, str) and _is_orphan_managed_path(layer, live_media_paths, managed_roots):
                        new_layers.append(None)
                        layers_changed = True
                    else:
                        new_layers.append(layer)
                if layers_changed:
                    obj["_input_paint_layers"] = new_layers
                    changed = True

            # Reconcile _original_input_hashes whenever any image slot, ID, or retained ref was scrubbed.
            if (
                path_key == "input_images"
                and isinstance(obj.get("_original_input_hashes"), list)
                and (bad_indices or had_deleted_id or nulled_id_indices or scrubbed_retained_ref)
            ):
                hashes_val = obj["_original_input_hashes"]
                orig_slot_count = len(paths_val) if has_paths_list else (len(ids_val) if has_ids_list else 0)
                if (
                    bad_indices
                    and is_positional_ids
                    and not nulled_id_indices
                    and not scrubbed_retained_ref
                    and len(hashes_val) == orig_slot_count
                ):
                    obj["_original_input_hashes"] = [
                        h for idx, h in enumerate(hashes_val) if idx not in bad_indices
                    ]
                    changed = True
                else:
                    # Compact (or ID-nulled) hashes: derive allowed hashes from surviving
                    # original/input refs (paths, int/numeric-string/dict media IDs, and
                    # unindexed files on disk) and surviving IDs.
                    allowed_hashes: set[str] = set()
                    path_map = live_media_path_to_hash or {}
                    id_map = live_media_id_to_hash or {}
                    id_to_path = live_media_id_to_path or {}
                    surviving_ref_lists = (
                        obj.get("_original_input_paths"),
                        obj.get("input_images"),
                    )
                    has_surviving_path_evidence = False
                    has_surviving_live_id = False
                    for rlist in surviving_ref_lists:
                        if not isinstance(rlist, list):
                            continue
                        for ref in rlist:
                            ref_has_path, ref_has_live_id = _collect_hashes_from_input_ref(
                                ref,
                                live_media_ids,
                                path_map,
                                id_map,
                                id_to_path,
                                file_hash_cache,
                                allowed_hashes,
                            )
                            has_surviving_path_evidence = has_surviving_path_evidence or ref_has_path
                            has_surviving_live_id = has_surviving_live_id or ref_has_live_id

                    surviving_ids = obj.get(id_key)
                    if isinstance(surviving_ids, list):
                        for mid in surviving_ids:
                            _, mid_is_live = _collect_hashes_from_input_ref(
                                mid,
                                live_media_ids,
                                path_map,
                                id_map,
                                id_to_path,
                                file_hash_cache,
                                allowed_hashes,
                            )
                            has_surviving_live_id = has_surviving_live_id or mid_is_live

                    if (
                        not has_surviving_path_evidence
                        and not id_map
                        and not id_to_path
                        and has_surviving_live_id
                        and live_media_hashes is not None
                    ):
                        allowed_hashes.update(live_media_hashes)

                    filtered_hashes = [
                        h for h in hashes_val if isinstance(h, str) and h in allowed_hashes
                    ]
                    if filtered_hashes != hashes_val:
                        obj["_original_input_hashes"] = filtered_hashes
                        changed = True

            if isinstance(obj.get(path_key), list):
                for item in obj[path_key]:
                    if isinstance(item, dict) and _scrub_orphan_job_params(
                        item,
                        live_media_ids,
                        live_media_paths,
                        managed_roots,
                        live_media_hashes,
                        live_media_path_to_hash,
                        live_media_id_to_hash,
                        file_hash_cache,
                        live_media_id_to_path,
                    ):
                        changed = True

        for key in list(obj.keys()):
            if key in handled_keys:
                continue
            val = obj[key]
            if (
                key in (
                    "source_media_id",
                    "media_id",
                    "input_media_id",
                    "input_video_media_id",
                    "input_audio_media_id",
                    "reference_media_id",
                    "inspired_by_media_id",
                )
                and _is_int_id(val)
                and val not in live_media_ids
            ):
                obj[key] = None
                changed = True
            elif (
                key in (
                    "media_ids",
                    "input_media_ids",
                    "input_video_media_ids",
                    "input_audio_media_ids",
                    "source_media_ids",
                )
                and isinstance(val, list)
            ):
                filtered = [v for v in val if not (_is_int_id(v) and v not in live_media_ids)]
                if filtered != val:
                    obj[key] = filtered
                    changed = True
            elif isinstance(val, str) and _is_orphan_managed_path(val, live_media_paths, managed_roots):
                obj[key] = None
                changed = True
            elif isinstance(val, list):
                new_list = []
                list_changed = False
                for entry in val:
                    if isinstance(entry, str) and _is_orphan_managed_path(entry, live_media_paths, managed_roots):
                        list_changed = True
                        continue
                    if isinstance(entry, dict):
                        entry_mid = entry.get("media_id")
                        if entry_mid is None:
                            entry_mid = entry.get("mediaId")
                        if entry_mid is None:
                            entry_mid = entry.get("id")
                        entry_path = entry.get("path") or entry.get("file_path") or entry.get("source_path")
                        if (_is_int_id(entry_mid) and entry_mid not in live_media_ids) or (
                            isinstance(entry_path, str)
                            and _is_orphan_managed_path(entry_path, live_media_paths, managed_roots)
                        ):
                            list_changed = True
                            continue
                        if _scrub_orphan_job_params(
                            entry,
                            live_media_ids,
                            live_media_paths,
                            managed_roots,
                            live_media_hashes,
                            live_media_path_to_hash,
                            live_media_id_to_hash,
                            file_hash_cache,
                            live_media_id_to_path,
                        ):
                            list_changed = True
                    new_list.append(entry)
                if list_changed:
                    obj[key] = new_list
                    changed = True
            elif isinstance(val, dict):
                entry_mid = val.get("media_id")
                if entry_mid is None:
                    entry_mid = val.get("mediaId")
                entry_path = val.get("path") or val.get("file_path") or val.get("source_path")
                if (_is_int_id(entry_mid) and entry_mid not in live_media_ids) or (
                    isinstance(entry_path, str)
                    and _is_orphan_managed_path(entry_path, live_media_paths, managed_roots)
                ):
                    obj[key] = None
                    changed = True
                elif _scrub_orphan_job_params(
                    val,
                    live_media_ids,
                    live_media_paths,
                    managed_roots,
                    live_media_hashes,
                    live_media_path_to_hash,
                    live_media_id_to_hash,
                    file_hash_cache,
                    live_media_id_to_path,
                ):
                    changed = True
    elif isinstance(obj, list):
        for entry in obj:
            if _scrub_orphan_job_params(
                entry,
                live_media_ids,
                live_media_paths,
                managed_roots,
                live_media_hashes,
                live_media_path_to_hash,
                live_media_id_to_hash,
                file_hash_cache,
                live_media_id_to_path,
            ):
                changed = True
    return changed


async def _sweep_generation_jobs(
    session: AsyncSession,
    *,
    live_media_ids: set[int],
    live_asset_ids: set[int],
    live_media_paths: set[str],
    live_media_hashes: Optional[set[str]] = None,
    live_media_path_to_hash: Optional[dict[str, str]] = None,
    live_media_id_to_hash: Optional[dict[int, str]] = None,
    live_media_id_to_path: Optional[dict[int, str]] = None,
    existing_chat_ids: set[int],
    managed_roots: tuple[Path, ...],
) -> tuple[int, int]:
    """Delete orphaned/historical generation jobs and scrub surviving job inputs."""
    from generation_queue import _scrubbed_batch_parameters

    jobs = list(await session.scalars(select(GenerationJob)))
    if not jobs:
        return 0, 0

    unsettled_batch_ids = _compute_unsettled_batch_ids(jobs)

    removed = 0
    scrubbed = 0
    deleted_ids: set[int] = set()

    def _scrub_active_batch_tombstone(job: GenerationJob) -> bool:
        changed = False
        if job.result_media_id is not None:
            job.result_media_id = None
            changed = True
        if job.result_media_ids is not None:
            job.result_media_ids = None
            changed = True
        if job.result_asset_id is not None:
            job.result_asset_id = None
            changed = True
        if job.batch_output_set_id is not None and job.batch_output_set_id not in live_media_ids:
            job.batch_output_set_id = None
            changed = True
        new_params = _scrubbed_batch_parameters(job.parameters)
        if new_params != job.parameters:
            job.parameters = new_params
            changed = True
        return changed

    # Pass 1: delete orphaned completed jobs & standalone failed/cancelled jobs.
    for job in jobs:
        if job.status in _ACTIVE_JOB_STATUSES:
            continue

        in_unsettled_batch = bool(job.batch_id and job.batch_id in unsettled_batch_ids)

        if job.status in ("failed", "cancelled") and not job.batch_id:
            deleted_ids.add(job.id)
            await session.delete(job)
            removed += 1
            continue

        if job.status == "completed":
            if job.batch_output_set_id is not None and job.batch_output_set_id not in live_media_ids:
                job.batch_output_set_id = None
            if job.result_asset_id is not None and job.result_asset_id not in live_asset_ids:
                job.result_asset_id = None

            # Deleted chat-owned job
            if job.output_context_kind == "chat" and job.output_context_id:
                cid = _parse_positive_int(job.output_context_id)
                if cid is not None and cid not in existing_chat_ids:
                    if in_unsettled_batch:
                        if _scrub_active_batch_tombstone(job):
                            scrubbed += 1
                    else:
                        deleted_ids.add(job.id)
                        await session.delete(job)
                        removed += 1
                    continue

            if job.result_media_ids is not None:
                try:
                    parsed_ids = json.loads(job.result_media_ids)
                except (ValueError, TypeError):
                    parsed_ids = []
                if not isinstance(parsed_ids, list):
                    parsed_ids = []
                surviving = [mid for mid in parsed_ids if _is_int_id(mid) and mid in live_media_ids]
                primary_live = job.result_media_id is not None and job.result_media_id in live_media_ids
                if not surviving and not primary_live:
                    if in_unsettled_batch:
                        if _scrub_active_batch_tombstone(job):
                            scrubbed += 1
                    else:
                        deleted_ids.add(job.id)
                        await session.delete(job)
                        removed += 1
                    continue
                if len(surviving) != len(parsed_ids) or (job.result_media_id is not None and not primary_live):
                    job.result_media_ids = json.dumps(surviving)
                    if not primary_live:
                        job.result_media_id = surviving[0] if surviving else None
                    scrubbed += 1
            elif job.result_media_id is not None:
                if job.result_media_id not in live_media_ids:
                    if in_unsettled_batch:
                        if _scrub_active_batch_tombstone(job):
                            scrubbed += 1
                    else:
                        deleted_ids.add(job.id)
                        await session.delete(job)
                        removed += 1
                    continue
            elif job.result_asset_id is None and job.batch_output_set_id is None:
                # Completed job with zero surviving outputs (e.g. legacy NULLed result_media_id).
                if in_unsettled_batch:
                    if _scrub_active_batch_tombstone(job):
                        scrubbed += 1
                else:
                    deleted_ids.add(job.id)
                    await session.delete(job)
                    removed += 1
                continue

    # Pass 2: handle batched failed/cancelled jobs once their batch has settled.
    by_batch: dict[str, list[GenerationJob]] = {}
    for job in jobs:
        if job.id in deleted_ids or not job.batch_id:
            continue
        by_batch.setdefault(job.batch_id, []).append(job)

    for batch_id, batch_jobs in by_batch.items():
        if batch_id in unsettled_batch_ids:
            # Preserve retryable failed/cancelled sibling parameters until settlement.
            continue
        has_surviving_completed = any(j.status == "completed" for j in batch_jobs)
        for job in batch_jobs:
            if job.status not in ("failed", "cancelled"):
                continue
            if not has_surviving_completed:
                deleted_ids.add(job.id)
                await session.delete(job)
                removed += 1
            else:
                new_params = _scrubbed_batch_parameters(job.parameters)
                if new_params != job.parameters:
                    job.parameters = new_params
                    scrubbed += 1

    # Pass 3: scrub input references to deleted media on surviving completed jobs.
    file_hash_cache: dict[str, Optional[str]] = {}
    for job in jobs:
        if job.id in deleted_ids or job.status in _ACTIVE_JOB_STATUSES:
            continue
        if job.status != "completed" or not job.parameters:
            continue
        try:
            parsed = json.loads(job.parameters)
        except (ValueError, TypeError):
            continue
        if _scrub_orphan_job_params(
            parsed,
            live_media_ids,
            live_media_paths,
            managed_roots,
            live_media_hashes,
            live_media_path_to_hash,
            live_media_id_to_hash,
            file_hash_cache,
            live_media_id_to_path,
        ):
            job.parameters = json.dumps(parsed)
            scrubbed += 1

    return removed, scrubbed


async def _sweep_postprocessing_chain_runs(
    session: AsyncSession,
    *,
    live_media_ids: set[int],
) -> tuple[int, int]:
    runs = list(await session.scalars(select(PostProcessingChainRun)))
    removed = 0
    scrubbed = 0
    for run in runs:
        if run.status == "running":
            continue
        if run.base_media_id not in live_media_ids:
            await session.delete(run)
            removed += 1
            continue

        changed = False
        if run.last_good_media_id is not None and run.last_good_media_id not in live_media_ids:
            run.last_good_media_id = None
            changed = True
        if run.final_media_id is not None and run.final_media_id not in live_media_ids:
            run.final_media_id = None
            changed = True

        if run.step_results:
            try:
                steps = json.loads(run.step_results)
            except (ValueError, TypeError):
                steps = None
            if isinstance(steps, list):
                steps_changed = False
                new_steps = []
                for step in steps:
                    if (
                        isinstance(step, dict)
                        and _is_int_id(step.get("media_id"))
                        and step["media_id"] not in live_media_ids
                    ):
                        new_steps.append({"status": step.get("status"), "deleted": True})
                        steps_changed = True
                    else:
                        new_steps.append(step)
                if steps_changed:
                    run.step_results = json.dumps(new_steps)
                    changed = True

        if changed:
            if run.final_media_id is None and run.last_good_media_id is None:
                try:
                    steps = json.loads(run.step_results) if run.step_results else []
                except (ValueError, TypeError):
                    steps = []
                if steps and all(isinstance(s, dict) and s.get("deleted") for s in steps):
                    await session.delete(run)
                    removed += 1
                    continue
            scrubbed += 1

    return removed, scrubbed


async def _sweep_media_actions(
    session: AsyncSession,
    *,
    live_media_ids: set[int],
    live_asset_ids: set[int],
) -> int:
    rows = list(await session.scalars(select(MediaAction)))
    removed = 0
    for action in rows:
        orphan = False
        if action.media_id is not None and action.media_id not in live_media_ids:
            orphan = True
        elif action.asset_id is not None and action.asset_id not in live_asset_ids:
            orphan = True
        elif action.detail:
            try:
                detail = json.loads(action.detail)
            except (ValueError, TypeError):
                detail = None
            if isinstance(detail, dict):
                media_refs = (
                    detail.get("result_media_id"),
                    detail.get("media_id"),
                    detail.get("source_media_id"),
                )
                asset_refs = (
                    detail.get("asset_id"),
                    detail.get("result_asset_id"),
                )
                if any(_is_int_id(v) and v not in live_media_ids for v in media_refs):
                    orphan = True
                elif any(_is_int_id(v) and v not in live_asset_ids for v in asset_refs):
                    orphan = True
        if orphan:
            await session.delete(action)
            removed += 1
    return removed


def _tool_state_item_is_orphan(
    entry: Any,
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
) -> bool:
    if _is_int_id(entry):
        return entry not in live_media_ids
    if isinstance(entry, str):
        return _is_orphan_managed_path(entry, live_media_paths, managed_roots)
    if isinstance(entry, dict):
        for id_key in ("media_id", "mediaId", "id"):
            val = entry.get(id_key)
            if _is_int_id(val) and val not in live_media_ids:
                return True
        for path_key in ("path", "file_path", "source_path", "originalPath"):
            val = entry.get(path_key)
            if isinstance(val, str) and _is_orphan_managed_path(val, live_media_paths, managed_roots):
                return True
    return False


def _scrub_orphan_tool_state_dict(
    state: dict[str, Any],
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
) -> bool:
    changed = False
    list_keys = (
        "inputImages",
        "inpaintRefImages",
        "inputVideos",
        "inputAudios",
        "videoImages",
        "keyframes",
        "referenceImages",
        "input_images",
        "input_videos",
        "input_audios",
    )
    single_keys = (
        "remixSource",
        "dismissedRemix",
        "sourceImage",
        "sourceMedia",
        "inputImage",
        "source_media",
        "startImage",
        "endImage",
    )

    primary_removed = False
    for key in list_keys:
        val = state.get(key)
        if isinstance(val, list):
            filtered = [
                item
                for item in val
                if not _tool_state_item_is_orphan(item, live_media_ids, live_media_paths, managed_roots)
            ]
            if len(filtered) != len(val):
                state[key] = filtered
                changed = True
                if key == "inputImages":
                    primary_removed = True

    for key in single_keys:
        val = state.get(key)
        if val is not None and _tool_state_item_is_orphan(
            val, live_media_ids, live_media_paths, managed_roots
        ):
            state[key] = None
            changed = True
            primary_removed = True

    for id_key in ("source_media_id", "sourceMediaId", "media_id", "mediaId"):
        val = state.get(id_key)
        if _is_int_id(val) and val not in live_media_ids:
            state[id_key] = None
            changed = True
            primary_removed = True

    if primary_removed:
        for mask_key in ("maskDataUrl", "maskBlobId", "maskPath", "mask"):
            if state.get(mask_key):
                state[mask_key] = None
                changed = True

    for nested_key in ("params", "globalPrefs", "parameters", "videoImages"):
        nested = state.get(nested_key)
        if isinstance(nested, dict):
            if _scrub_orphan_tool_state_dict(nested, live_media_ids, live_media_paths, managed_roots):
                changed = True

    return changed


async def _sweep_tool_states(
    session: AsyncSession,
    *,
    live_media_ids: set[int],
    live_media_paths: set[str],
    managed_roots: tuple[Path, ...],
) -> int:
    rows = list(
        await session.scalars(select(ToolState).where(ToolState.state.is_not(None)))
    )
    scrubbed = 0
    now = datetime.utcnow()
    for row in rows:
        try:
            parsed = json.loads(row.state) if row.state else None
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and _scrub_orphan_tool_state_dict(
            parsed, live_media_ids, live_media_paths, managed_roots
        ):
            row.state = json.dumps(parsed)
            row.updated_at = now
            scrubbed += 1
    return scrubbed


async def _sweep_llm_traces(
    session: AsyncSession,
    *,
    existing_chat_ids: set[int],
) -> int:
    """Delete LLMTrace rows belonging to deleted chats, cleared chats, or deleted tool items."""
    traces = list(await session.scalars(select(LLMTrace)))
    if not traces:
        return 0

    chat_ids_with_items = set(
        await session.scalars(select(ChatItem.chat_id).distinct())
    )
    live_tool_call_pairs = set(
        (
            await session.execute(
                select(ChatItem.chat_id, ChatItem.tool_call_id).where(
                    ChatItem.tool_call_id.is_not(None)
                )
            )
        ).all()
    )
    # Delegate traces store str(parent_item_id) in LLMTrace.tool_call_id.
    live_item_id_pairs = {
        (int(chat_id), str(item_id))
        for chat_id, item_id in (
            await session.execute(select(ChatItem.chat_id, ChatItem.id))
        ).all()
    }

    removed = 0
    for trace in traces:
        orphan = False
        if trace.chat_id not in existing_chat_ids:
            orphan = True
        elif trace.chat_id not in chat_ids_with_items:
            orphan = True
        elif trace.tool_call_id:
            pair = (trace.chat_id, trace.tool_call_id)
            if pair not in live_tool_call_pairs and pair not in live_item_id_pairs:
                orphan = True
        if orphan:
            await session.delete(trace)
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# Flow runtime DB scrubbing + VACUUM (state.db & equation_store)
# ---------------------------------------------------------------------------


def _scrub_flow_json_orphan_media_refs(obj: Any, live_media_ids: set[int]) -> bool:
    """Recursively tombstone deleted (non-live) media IDs inside flow JSON payloads."""
    changed = False
    if isinstance(obj, dict):
        if _is_int_id(obj.get("media_id")) and obj["media_id"] not in live_media_ids:
            obj.clear()
            obj["deleted"] = True
            return True
        for key in list(obj.keys()):
            val = obj[key]
            if (
                key in ("media_id", "source_media_id", "result_media_id")
                and _is_int_id(val)
                and val not in live_media_ids
            ):
                obj[key] = None
                changed = True
            elif key in ("media_ids", "result_media_ids") and isinstance(val, list):
                filtered = [v for v in val if not (_is_int_id(v) and v not in live_media_ids)]
                if filtered != val:
                    obj[key] = filtered
                    changed = True
            elif _scrub_flow_json_orphan_media_refs(val, live_media_ids):
                changed = True
    elif isinstance(obj, list):
        for item in obj:
            if _scrub_flow_json_orphan_media_refs(item, live_media_ids):
                changed = True
    return changed


def _value_references_orphan_media_ids(value: Any, live_media_ids: set[int]) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if (
                key in ("media_id", "source_media_id", "result_media_id")
                and _is_int_id(item)
                and item not in live_media_ids
            ):
                return True
            if key in ("media_ids", "result_media_ids") and isinstance(item, list):
                if any(_is_int_id(mid) and mid not in live_media_ids for mid in item):
                    return True
            if _value_references_orphan_media_ids(item, live_media_ids):
                return True
    elif isinstance(value, list):
        return any(_value_references_orphan_media_ids(item, live_media_ids) for item in value)
    return False


def _assert_wal_checkpoint_not_busy(row: Any) -> None:
    """Raise if SQLite's PRAGMA wal_checkpoint(TRUNCATE) reported busy != 0."""
    if row is not None and len(row) >= 1 and int(row[0]) != 0:
        raise RuntimeError(f"SQLite WAL checkpoint busy (busy={row[0]})")


def _vacuum_sqlite_file(db_path: Path) -> bool:
    """Run PRAGMA secure_delete=ON, VACUUM, and WAL TRUNCATE on a standalone SQLite DB."""
    if not db_path.is_file():
        return False
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("VACUUM")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        _assert_wal_checkpoint_not_busy(row)
        return True
    finally:
        conn.close()


def _scrub_and_vacuum_flow_state_db(db_path: Path, live_media_ids: set[int]) -> tuple[int, bool]:
    """Scrub orphaned media refs in a flow state.db, then VACUUM with secure_delete=ON."""
    if not db_path.is_file():
        return 0, False
    modified = 0
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "equations" in tables:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(equations)").fetchall()
            }
            has_media_ids = "result_media_ids" in cols
            select_cols = "id, result, definition" + (", result_media_ids" if has_media_ids else "")
            eq_rows = conn.execute(f"SELECT {select_cols} FROM equations").fetchall()
            for row in eq_rows:
                row_changed = False
                new_result = row["result"]
                new_def = row["definition"]
                new_mids = row["result_media_ids"] if has_media_ids else None

                if has_media_ids and new_mids:
                    try:
                        ids = json.loads(new_mids)
                        if isinstance(ids, list):
                            filtered = [v for v in ids if not (_is_int_id(v) and v not in live_media_ids)]
                            if filtered != ids:
                                new_mids = json.dumps(filtered)
                                row_changed = True
                                if not filtered:
                                    new_result = None
                    except (ValueError, TypeError):
                        pass

                if new_result:
                    try:
                        parsed = json.loads(new_result)
                        if _scrub_flow_json_orphan_media_refs(parsed, live_media_ids):
                            new_result = json.dumps(parsed)
                            row_changed = True
                    except (ValueError, TypeError):
                        pass

                if new_def:
                    try:
                        parsed = json.loads(new_def)
                        if _scrub_flow_json_orphan_media_refs(parsed, live_media_ids):
                            new_def = json.dumps(parsed)
                            row_changed = True
                    except (ValueError, TypeError):
                        pass

                if row_changed:
                    if has_media_ids:
                        conn.execute(
                            "UPDATE equations SET result = ?, result_media_ids = ?, definition = ? WHERE id = ?",
                            (new_result, new_mids, new_def, row["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE equations SET result = ?, definition = ? WHERE id = ?",
                            (new_result, new_def, row["id"]),
                        )
                    modified += 1

        if "tasks" in tables:
            task_rows = conn.execute(
                "SELECT id, payload, resolution FROM tasks WHERE payload IS NOT NULL OR resolution IS NOT NULL"
            ).fetchall()
            for row in task_rows:
                row_changed = False
                new_payload = row["payload"]
                new_resolution = row["resolution"]
                if new_payload:
                    try:
                        parsed = json.loads(new_payload)
                        if _scrub_flow_json_orphan_media_refs(parsed, live_media_ids):
                            new_payload = json.dumps(parsed)
                            row_changed = True
                    except (ValueError, TypeError):
                        pass
                if new_resolution:
                    try:
                        parsed = json.loads(new_resolution)
                        if _scrub_flow_json_orphan_media_refs(parsed, live_media_ids):
                            new_resolution = json.dumps(parsed)
                            row_changed = True
                    except (ValueError, TypeError):
                        pass
                if row_changed:
                    conn.execute(
                        "UPDATE tasks SET payload = ?, resolution = ? WHERE id = ?",
                        (new_payload, new_resolution, row["id"]),
                    )
                    modified += 1

        if "hitl_results" in tables:
            hitl_rows = conn.execute(
                "SELECT id, resolution FROM hitl_results WHERE resolution IS NOT NULL"
            ).fetchall()
            for row in hitl_rows:
                try:
                    parsed = json.loads(row["resolution"])
                except (ValueError, TypeError):
                    continue
                if _scrub_flow_json_orphan_media_refs(parsed, live_media_ids):
                    conn.execute(
                        "UPDATE hitl_results SET resolution = ? WHERE id = ?",
                        (json.dumps(parsed), row["id"]),
                    )
                    modified += 1

        if modified:
            conn.commit()
    finally:
        conn.close()

    vacuumed = _vacuum_sqlite_file(db_path)
    return modified, vacuumed


def _scrub_and_vacuum_equation_store(
    store_dir: Path,
    live_media_ids: set[int],
) -> tuple[int, bool]:
    """Delete orphan equation_store entries and blobs, then VACUUM with secure_delete=ON."""
    db_path = store_dir / "equations.db"
    if not db_path.is_file():
        return 0, False

    removed = 0
    referenced_blobs: set[str] = set()
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.row_factory = sqlite3.Row
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='equation_store_entries'"
        ).fetchone()
        if has_table:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(equation_store_entries)").fetchall()
            }
            has_mids = "result_media_ids" in cols
            select_sql = (
                "SELECT store_key, result_small, result_blob_hash"
                + (", result_media_ids" if has_mids else "")
                + " FROM equation_store_entries"
            )
            rows = conn.execute(select_sql).fetchall()
            keys_to_delete: list[str] = []
            for row in rows:
                matched = False
                if has_mids and row["result_media_ids"]:
                    try:
                        parsed_ids = json.loads(row["result_media_ids"])
                        if isinstance(parsed_ids, list) and any(
                            _is_int_id(mid) and mid not in live_media_ids
                            for mid in parsed_ids
                        ):
                            matched = True
                    except (ValueError, TypeError):
                        pass
                if not matched and row["result_small"]:
                    try:
                        parsed_small = json.loads(row["result_small"])
                        if _value_references_orphan_media_ids(parsed_small, live_media_ids):
                            matched = True
                    except (ValueError, TypeError):
                        pass
                if matched:
                    keys_to_delete.append(row["store_key"])
                elif row["result_blob_hash"]:
                    referenced_blobs.add(row["result_blob_hash"])

            if keys_to_delete:
                for chunk in sql_in_chunks(keys_to_delete):
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM equation_store_entries WHERE store_key IN ({placeholders})",
                        chunk,
                    )
                removed = len(keys_to_delete)
                conn.commit()
    finally:
        conn.close()

    # Remove unreferenced blobs under <store_dir>/blobs/
    blobs_dir = store_dir / "blobs"
    if blobs_dir.is_dir() and not blobs_dir.is_symlink():
        for bucket in _iterdir_strict(blobs_dir):
            if bucket.is_dir() and not bucket.is_symlink():
                for blob_file in _iterdir_strict(bucket):
                    if blob_file.name not in referenced_blobs:
                        _remove_path(blob_file)
                _remove_empty_dir(bucket)
            elif bucket.name not in referenced_blobs:
                _remove_path(bucket)

    vacuumed = _vacuum_sqlite_file(db_path)
    return removed, vacuumed


def _sweep_profile_flow_runtime(
    *,
    profile_id: str,
    profile_dir: Path,
    live_media_ids: set[int],
    live_flow_ids: set[int],
) -> tuple[int, int, int]:
    """Sweep orphaned flow dirs and scrub+VACUUM surviving flow/equation_store DBs."""
    from flow_runtime.paths import get_equation_store_dir, get_flows_root

    orphan_flows = 0
    records_scrubbed = 0
    dbs_vacuumed = 0

    for root in (get_flows_root(profile_id), profile_dir / "recipes"):
        if not root.is_dir() or root.is_symlink():
            continue
        for entry in _iterdir_strict(root):
            flow_id = _parse_positive_int(entry.name)
            if flow_id is None:
                continue
            if flow_id not in live_flow_ids:
                if _remove_path(entry):
                    orphan_flows += 1
            else:
                state_db = entry / "state.db"
                if state_db.is_file():
                    mod, vac = _scrub_and_vacuum_flow_state_db(state_db, live_media_ids)
                    records_scrubbed += mod
                    if vac:
                        dbs_vacuumed += 1
        _remove_empty_dir(root)

    eq_dir = get_equation_store_dir(profile_id)
    if (eq_dir / "equations.db").is_file():
        mod, vac = _scrub_and_vacuum_equation_store(eq_dir, live_media_ids)
        records_scrubbed += mod
        if vac:
            dbs_vacuumed += 1

    return orphan_flows, records_scrubbed, dbs_vacuumed


async def _vacuum_profile_db(db) -> bool:
    """Run PRAGMA secure_delete=ON, VACUUM, and WAL TRUNCATE on a profile DB."""
    async with db.async_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.exec_driver_sql("PRAGMA secure_delete = ON")
        await conn.exec_driver_sql("PRAGMA busy_timeout = 30000")
        await conn.exec_driver_sql("VACUUM")
        result = await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        _assert_wal_checkpoint_not_busy(result.fetchone())
    return True


async def _checkpoint_profile_db(db) -> bool:
    """Run strict WAL TRUNCATE on a profile DB, raising if checkpoint is busy."""
    async with db.async_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.exec_driver_sql("PRAGMA busy_timeout = 30000")
        result = await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        _assert_wal_checkpoint_not_busy(result.fetchone())
    return True


# ---------------------------------------------------------------------------
# Public per-profile sweep entry point
# ---------------------------------------------------------------------------


async def run_privacy_upgrade_sweep_for_profile(profile_id: str) -> ProfileSweepStats:
    """Run the idempotent one-time privacy upgrade sweep for one profile."""
    from config import get_settings

    stats = ProfileSweepStats()
    registry = get_database_registry()
    if not registry.has_profile(profile_id):
        stats.skipped = True
        return stats

    db = registry.get_database(profile_id)
    async with db.async_session_maker() as session:
        if await is_profile_swept(session):
            stats.skipped = True
            return stats

    settings = get_settings()
    profile_dir = app_dirs.get_profile_dir(profile_id)
    cache_dir = app_dirs.get_cache_dir()
    cache_dir_resolved = _resolve_safe(cache_dir)
    raw_db_path = getattr(db, "db_path", None)
    db_file_dir = Path(raw_db_path).parent if raw_db_path and str(raw_db_path) != ":memory:" else None

    managed_roots_list = [_resolve_safe(profile_dir), cache_dir_resolved]
    try:
        managed_roots_list.append(_resolve_safe(settings.get_upload_directory()))
    except Exception:  # noqa: BLE001
        pass
    managed_roots = tuple(dict.fromkeys(managed_roots_list))

    with ProfileScope(profile_id):
        # 1. Pre-migration DB backups inside profile dir & db file dir.
        backup_dirs = [profile_dir]
        if db_file_dir is not None:
            backup_dirs.append(db_file_dir)
        stats.pre_migration_removed = await asyncio.to_thread(
            _remove_pre_migration_backups, backup_dirs
        )

        # 2. Legacy Fluent disk cache (<profile_dir>/prompt_programs/).
        stats.fluent_cache_removed = await asyncio.to_thread(
            _remove_legacy_fluent_cache, profile_dir
        )

        # 3. Per-profile DB + profile-scoped disk sweep inside one session.
        async with db.async_session_maker() as session:
            # Surviving sets (ALWAYS include in-Trash items so we never delete Trash).
            live_media_rows = (
                await session.execute(
                    select(MediaItem.id, MediaItem.file_path, MediaItem.file_hash)
                )
            ).all()
            live_media_ids: set[int] = {int(row[0]) for row in live_media_rows}
            live_media_paths: set[str] = set()
            live_media_hashes: set[str] = set()
            live_media_path_to_hash: dict[str, str] = {}
            live_media_id_to_hash: dict[int, str] = {}
            live_media_id_to_path: dict[int, str] = {}
            for raw_id, raw_path, raw_hash in live_media_rows:
                mid_int = int(raw_id)
                hash_str = str(raw_hash) if raw_hash else None
                if hash_str:
                    live_media_hashes.add(hash_str)
                    live_media_id_to_hash[mid_int] = hash_str
                if raw_path:
                    path_str = str(raw_path)
                    resolved_str = str(_resolve_safe(raw_path))
                    live_media_paths.add(path_str)
                    live_media_paths.add(resolved_str)
                    live_media_id_to_path[mid_int] = path_str
                    if hash_str:
                        live_media_path_to_hash[path_str] = hash_str
                        live_media_path_to_hash[resolved_str] = hash_str

            live_asset_ids: set[int] = set(
                await session.scalars(select(Asset.id))
            )
            existing_chat_ids: set[int] = set(
                await session.scalars(select(Chat.id))
            )
            # Include soft-deleted (in-Trash) flows because restore can bring them back.
            live_flow_ids: set[int] = set(
                await session.scalars(select(Flow.id))
            )
            project_root_paths: list[str] = [
                p for p in await session.scalars(select(Project.root_path)) if p
            ]

            # Paths currently owned by active delete operations must stay untouched
            # so the delete worker can finalize them at their persisted locators.
            deleting_artifact_paths: set[Path] = {
                _resolve_safe(loc)
                for loc in await session.scalars(
                    select(ManagedArtifact.locator).where(
                        ManagedArtifact.state == "deleting",
                        ManagedArtifact.deleted_at.is_(None),
                    )
                )
                if loc
            }

            # Live (or actively deleting) receipt locators for this profile.
            protected_receipt_paths: set[Path] = set()
            receipt_rows = (
                await session.execute(
                    select(
                        ManagedArtifact.locator,
                        ManagedArtifact.media_id,
                        ManagedArtifact.state,
                    ).where(
                        ManagedArtifact.artifact_kind.in_(("generation_receipt", "generation_receipt_file")),
                        ManagedArtifact.deleted_at.is_(None),
                    )
                )
            ).all()
            for loc, mid, state in receipt_rows:
                if loc and (state == "deleting" or mid is None or mid in live_media_ids):
                    protected_receipt_paths.add(_resolve_safe(loc))

            active_job_dirs: set[Path] = set()
            active_job_cache_paths: set[Path] = set()
            profile_jobs = list(await session.scalars(select(GenerationJob)))
            profile_unsettled_batches = _compute_unsettled_batch_ids(profile_jobs)
            for job in profile_jobs:
                if not _is_retryable_or_active_job(job, profile_unsettled_batches):
                    continue
                fp = job.folder_path
                params_raw = job.parameters
                if fp:
                    fp_resolved = _resolve_safe(fp)
                    active_job_dirs.add(fp_resolved)
                    if fp_resolved.is_relative_to(cache_dir_resolved):
                        active_job_cache_paths.add(fp_resolved)
                if params_raw:
                    try:
                        parsed_params = json.loads(params_raw)
                    except (ValueError, TypeError):
                        parsed_params = None
                    if parsed_params is not None:
                        _collect_paths_under_root(parsed_params, active_job_cache_paths, cache_dir_resolved)

            # 3a. Orphaned image_stacks/<doc_id>/ + ManagedArtifact backfill.
            orphan_stacks, registered_stacks = await _sweep_image_stacks(
                session,
                profile_id=profile_id,
                profile_dir=profile_dir,
                live_media_ids=live_media_ids,
                protected_paths=deleting_artifact_paths,
            )
            stats.orphan_stacks_removed = orphan_stacks
            stats.stacks_registered = registered_stacks

            # 3b. Orphaned per-profile chat workspaces.
            stats.orphan_workspaces_removed = await asyncio.to_thread(
                _sweep_profile_chat_workspaces,
                profile_id=profile_id,
                profile_dir=profile_dir,
                existing_chat_ids=existing_chat_ids,
                project_root_paths=project_root_paths,
                protected_paths=deleting_artifact_paths,
            )

            # 3c. Historical workspace_migrations payloads.
            stats.workspace_migrations_scrubbed = await _sweep_workspace_migrations(session)

            # 3d. Expired closed ToolView tabs, orphan chat drafts, orphan workspace_blobs.
            (
                stats.workspace_docs_purged,
                stats.orphan_chat_drafts_removed,
                stats.workspace_blobs_removed,
            ) = await _sweep_workspace_docs_and_blobs(
                session,
                profile_id=profile_id,
                existing_chat_ids=existing_chat_ids,
            )

            # 3e. Orphaned/historical generation_jobs.
            (
                stats.generation_jobs_removed,
                stats.generation_jobs_scrubbed,
            ) = await _sweep_generation_jobs(
                session,
                live_media_ids=live_media_ids,
                live_asset_ids=live_asset_ids,
                live_media_paths=live_media_paths,
                live_media_hashes=live_media_hashes,
                live_media_path_to_hash=live_media_path_to_hash,
                live_media_id_to_hash=live_media_id_to_hash,
                live_media_id_to_path=live_media_id_to_path,
                existing_chat_ids=existing_chat_ids,
                managed_roots=managed_roots,
            )

            # 3f. PostProcessingChainRun orphans.
            (
                stats.chain_runs_removed,
                stats.chain_runs_scrubbed,
            ) = await _sweep_postprocessing_chain_runs(
                session,
                live_media_ids=live_media_ids,
            )

            # 3g. MediaAction orphans.
            stats.media_actions_removed = await _sweep_media_actions(
                session,
                live_media_ids=live_media_ids,
                live_asset_ids=live_asset_ids,
            )

            # 3h. ToolState deleted media reference scrub.
            stats.tool_states_scrubbed = await _sweep_tool_states(
                session,
                live_media_ids=live_media_ids,
                live_media_paths=live_media_paths,
                managed_roots=managed_roots,
            )

            # 3i. LLMTrace orphans.
            stats.llm_traces_removed = await _sweep_llm_traces(
                session,
                existing_chat_ids=existing_chat_ids,
            )

            await session.commit()

        # 4. Per-profile flow_runtime DBs (state.db + equation_store) with secure_delete + VACUUM.
        (
            stats.orphan_flows_removed,
            stats.flow_records_scrubbed,
            stats.flow_dbs_vacuumed,
        ) = await asyncio.to_thread(
            _sweep_profile_flow_runtime,
            profile_id=profile_id,
            profile_dir=profile_dir,
            live_media_ids=live_media_ids,
            live_flow_ids=live_flow_ids,
        )

        # 5. Strictly profile-private .stp-receipts directories.
        #    Configured folders and legacy_managed_roots may be shared across
        #    profiles, so their .stp-receipts are swept only in the install-level
        #    sweep after collecting protected receipts across every profile.
        receipt_parent_dirs: list[Path] = [
            app_dirs.get_managed_staging_dir(profile_id, "generated"),
            app_dirs.get_managed_staging_dir(profile_id, "uploads"),
            profile_dir,
        ]

        seen_receipt_roots: set[Path] = set()
        for parent_dir in receipt_parent_dirs:
            parent_resolved = _resolve_safe(parent_dir)
            if parent_resolved in active_job_dirs:
                continue
            receipts_dir = parent_dir / ".stp-receipts"
            receipts_resolved = _resolve_safe(receipts_dir)
            if receipts_resolved in seen_receipt_roots:
                continue
            seen_receipt_roots.add(receipts_resolved)
            stats.orphan_receipts_removed += await asyncio.to_thread(
                _sweep_receipts_dir, receipts_dir, protected_receipt_paths
            )

        # 6. Per-profile package-runs / package-renders subdirs (preserving active-job inputs).
        protected_cache_paths = deleting_artifact_paths | active_job_cache_paths
        for pkg_cache_name in ("package-runs", "package-renders"):
            pkg_profile_dir = cache_dir / pkg_cache_name / profile_id
            if pkg_profile_dir.exists() or pkg_profile_dir.is_symlink():
                await asyncio.to_thread(
                    _prune_dir_preserving_protected, pkg_profile_dir, protected_cache_paths
                )

        # 7. VACUUM profile DB with PRAGMA secure_delete = ON so freed pages from prior
        #    pre-Phase-1/2 deletes are physically reclaimed/zeroed on disk.
        stats.profile_db_vacuumed = await _vacuum_profile_db(db)

        # 8. Bump deletion_epoch and record completion marker ONLY after all steps succeed.
        async with db.async_session_maker() as session:
            stats.deletion_epoch = await _mark_profile_swept_and_bump_epoch(session)

    log.info(
        "privacy upgrade sweep completed for profile",
        profile=profile_id,
        **{k: v for k, v in asdict(stats).items() if k != "skipped"},
    )
    return stats


# ---------------------------------------------------------------------------
# Install-level global/shared cache & legacy path sweep
# ---------------------------------------------------------------------------


def _purge_untracked_cache_dirs(
    cache_dir: Path,
    *,
    protected_paths: Optional[set[Path]] = None,
) -> tuple[int, int]:
    """Purge pre-Phase-1/2 untracked cache directories and stray vision JPEGs.

    Preserves any file or directory listed in ``protected_paths`` (such as
    prepared inputs referenced by queued/active generation jobs or in-flight
    delete operations) and propagates non-ENOENT filesystem errors.
    """
    dirs_purged = 0
    vision_jpegs_removed = 0
    if not cache_dir.is_dir():
        return 0, 0

    protected = protected_paths or set()
    for subdir_name in _UNTRACKED_CACHE_SUBDIRS:
        target = cache_dir / subdir_name
        if target.exists() or target.is_symlink():
            if _prune_dir_preserving_protected(target, protected):
                dirs_purged += 1

    # Remove any stray Stimma-owned cached vision JPEGs directly inside <cache_dir>
    # (never descend into thumbnails/ or uploads/ here).
    for entry in _iterdir_strict(cache_dir):
        if (entry.is_file() or entry.is_symlink()) and entry.suffix.lower() in _VISION_JPEG_EXTENSIONS:
            if _is_protected(entry, protected):
                continue
            if _remove_path(entry):
                vision_jpegs_removed += 1

    return dirs_purged, vision_jpegs_removed


def _sweep_legacy_shared_workspaces(
    *,
    data_dir: Path,
    cache_dir: Path,
    profile_ids: list[str],
    all_chat_ids: set[int],
    protected_paths: set[Path],
) -> int:
    """Remove orphaned legacy shared chat workspaces not present in ANY profile DB."""
    removed = 0

    def _prune_legacy_chat_root(root: Path, *, check_profile_collision: bool) -> None:
        nonlocal removed
        if not root.is_dir() or root.is_symlink():
            return
        if check_profile_collision and _is_profile_root(root, profile_ids):
            return
        for entry in _iterdir_strict(root):
            cid = _parse_positive_int(entry.name)
            if cid is None or cid in all_chat_ids:
                continue
            if _is_protected(entry, protected_paths):
                continue
            if _remove_path(entry):
                removed += 1
        _remove_empty_dir(root)

    _prune_legacy_chat_root(data_dir / "chats", check_profile_collision=True)
    _prune_legacy_chat_root(cache_dir / "workspaces", check_profile_collision=False)

    legacy_projects = data_dir / "projects"
    if (
        legacy_projects.is_dir()
        and not legacy_projects.is_symlink()
        and not _is_profile_root(legacy_projects, profile_ids)
    ):
        for pdir in _iterdir_strict(legacy_projects):
            if not pdir.is_dir() or pdir.is_symlink():
                continue
            _prune_legacy_chat_root(pdir / "chats", check_profile_collision=False)
            _remove_empty_dir(pdir)
        _remove_empty_dir(legacy_projects)

    return removed


def _sweep_legacy_shared_flows(
    *,
    data_dir: Path,
    profile_ids: list[str],
    all_flow_ids: set[int],
    all_live_media_ids: set[int],
) -> tuple[int, int, bool]:
    """Retire legacy equation_store and clean/scrub remaining legacy flow dirs."""
    from flow_runtime.paths import retire_legacy_equation_store

    retired_eq = retire_legacy_equation_store(profile_ids=profile_ids)
    # retire_legacy_equation_store() suppresses OSError for normal boot; in the
    # strict upgrade sweep verify no recognized legacy artifacts were left behind.
    legacy_eq_dir = data_dir / "equation_store"
    if not _is_profile_root(legacy_eq_dir, profile_ids):
        if legacy_eq_dir.is_symlink() or legacy_eq_dir.is_file():
            raise OSError(f"Failed to retire legacy equation store path: {legacy_eq_dir}")
        if legacy_eq_dir.is_dir():
            for artifact_name in ("equations.db", "equations.db-wal", "equations.db-shm", "blobs"):
                artifact = legacy_eq_dir / artifact_name
                if artifact.exists() or artifact.is_symlink():
                    raise OSError(f"Failed to retire legacy equation store artifact: {artifact}")

    orphan_flows = 0
    scrubbed_dbs = 0

    for root_name in ("flows", "recipes"):
        root = data_dir / root_name
        if not root.is_dir() or root.is_symlink() or _is_profile_root(root, profile_ids):
            continue
        for entry in _iterdir_strict(root):
            flow_id = _parse_positive_int(entry.name)
            if flow_id is None:
                continue
            if flow_id not in all_flow_ids:
                if _remove_path(entry):
                    orphan_flows += 1
            else:
                state_db = entry / "state.db"
                if state_db.is_file():
                    _, vac = _scrub_and_vacuum_flow_state_db(state_db, all_live_media_ids)
                    if vac:
                        scrubbed_dbs += 1
        _remove_empty_dir(root)

    return orphan_flows, scrubbed_dbs, retired_eq


def _upload_dir_overlaps_source_folder(upload_dir: Path, source_folders: Iterable[Path]) -> bool:
    upload_resolved = _resolve_safe(upload_dir)
    for folder in source_folders:
        folder_resolved = _resolve_safe(folder)
        if (
            upload_resolved == folder_resolved
            or upload_resolved.is_relative_to(folder_resolved)
            or folder_resolved.is_relative_to(upload_resolved)
        ):
            return True
    return False


def _sweep_orphan_uploads(
    *,
    upload_dir: Path,
    source_folders: Iterable[Path],
    referenced_paths: set[str],
    referenced_text_blobs: list[str],
    protected_paths: set[Path],
) -> int:
    """Remove orphaned files inside ``settings.get_upload_directory()``.

    When ``upload_dir`` is a custom user-configured directory (i.e. not the
    app-owned default ``app_dirs.get_uploads_dir()``), only files whose names
    match Stimma's generated upload filename patterns are eligible for removal
    so unrelated user files in a shared folder are never deleted.
    """
    if not upload_dir.is_dir() or upload_dir.is_symlink():
        return 0
    if _upload_dir_overlaps_source_folder(upload_dir, source_folders):
        return 0

    is_default_uploads_dir = _resolve_safe(upload_dir) == _resolve_safe(app_dirs.get_uploads_dir())
    removed = 0
    for entry in _iterdir_strict(upload_dir):
        # Hidden directories such as .stp-receipts are handled separately.
        if entry.name.startswith("."):
            continue
        if not (entry.is_file() or entry.is_symlink()):
            continue
        if not is_default_uploads_dir and not _STIMMA_UPLOAD_FILENAME_RE.match(entry.name):
            continue
        entry_resolved = _resolve_safe(entry)
        if _is_protected(entry, protected_paths):
            continue
        if str(entry) in referenced_paths or str(entry_resolved) in referenced_paths:
            continue
        name = entry.name
        if any(name in blob for blob in referenced_text_blobs):
            continue
        if _remove_path(entry):
            removed += 1

    return removed


def _purge_orphan_thumbnail_cache_file(
    cache_path: Path,
    *,
    cache_dir_resolved: Path,
    profile_dir_resolved: Path,
    drag_snapshot_root_resolved: Path,
) -> None:
    """Remove an unshared orphaned thumbnail/snapshot cache file strictly within app-owned dirs."""
    resolved = _resolve_safe(cache_path)
    if not (
        resolved.is_relative_to(cache_dir_resolved)
        or resolved.is_relative_to(profile_dir_resolved)
    ):
        return
    if (
        _resolve_safe(cache_path.parent.parent) == drag_snapshot_root_resolved
        and cache_path.name.startswith("snapshot.")
    ):
        from drag_snapshots import purge_cached_path

        purge_cached_path(cache_path)
    else:
        _remove_path(cache_path)


async def run_install_privacy_upgrade_sweep(
    profile_ids: Optional[list[str]] = None,
) -> InstallSweepStats:
    """Run the idempotent install-level global/shared cache & legacy sweep."""
    from config import get_settings
    from drag_snapshots import purge_legacy_snapshots, snapshot_root

    stats = InstallSweepStats()
    if is_install_swept():
        stats.skipped = True
        return stats

    settings = get_settings()
    registry = get_database_registry()
    data_dir = app_dirs.get_data_dir()
    cache_dir = app_dirs.get_cache_dir()
    cache_dir_resolved = _resolve_safe(cache_dir)
    drag_snapshot_root_resolved = _resolve_safe(snapshot_root())
    resolved_profile_ids = (
        list(profile_ids)
        if profile_ids is not None
        else [p.id for p in settings.profiles]
    )

    # 1. Collect cross-profile allowlists BEFORE purging any shared cache or
    #    legacy directory (fail closed if any profile DB cannot be read).
    all_chat_ids: set[int] = set()
    all_flow_ids: set[int] = set()
    all_live_media_ids: set[int] = set()
    profile_live_media_ids_by_profile: dict[str, set[int]] = {}
    all_protected_paths: set[Path] = set()
    all_protected_receipt_paths: set[Path] = set()
    all_active_job_dirs: set[Path] = set()
    all_active_job_cache_paths: set[Path] = set()
    all_referenced_upload_paths: set[str] = set()
    all_referenced_text_blobs: list[str] = []
    all_source_folders: list[Path] = []
    all_legacy_managed_roots: list[Path] = []
    all_live_thumbnail_cache_paths: set[Path] = set()

    all_profiles_readable = True
    for pid in resolved_profile_ids:
        cfg = settings.get_profile(pid)
        if cfg is not None:
            for folder in cfg.folders or []:
                if getattr(folder, "path", None):
                    all_source_folders.append(Path(folder.path))
            for legacy_root in getattr(cfg, "legacy_managed_roots", None) or []:
                if legacy_root:
                    all_legacy_managed_roots.append(Path(legacy_root))

        if not registry.has_profile(pid):
            all_profiles_readable = False
            continue
        try:
            db = registry.get_database(pid)
            with ProfileScope(pid):
                async with db.async_session_maker() as session:
                    all_chat_ids.update(int(x) for x in await session.scalars(select(Chat.id)))
                    # Include soft-deleted (in-Trash) flows because restore can bring them back.
                    all_flow_ids.update(int(x) for x in await session.scalars(select(Flow.id)))

                    media_rows = (
                        await session.execute(select(MediaItem.id, MediaItem.file_path))
                    ).all()
                    profile_live_media_ids: set[int] = set()
                    for mid, fp in media_rows:
                        mid_int = int(mid)
                        profile_live_media_ids.add(mid_int)
                        all_live_media_ids.add(mid_int)
                        if fp:
                            all_referenced_upload_paths.add(str(fp))
                            all_referenced_upload_paths.add(str(_resolve_safe(fp)))
                    profile_live_media_ids_by_profile[pid] = profile_live_media_ids

                    for ext_path in await session.scalars(
                        select(StorageObject.external_path).where(StorageObject.external_path.is_not(None))
                    ):
                        if ext_path:
                            all_referenced_upload_paths.add(str(ext_path))
                            all_referenced_upload_paths.add(str(_resolve_safe(ext_path)))

                    artifact_rows = (
                        await session.execute(
                            select(
                                ManagedArtifact.locator,
                                ManagedArtifact.artifact_kind,
                                ManagedArtifact.media_id,
                                ManagedArtifact.state,
                            ).where(ManagedArtifact.deleted_at.is_(None))
                        )
                    ).all()
                    for loc, kind, mid, state in artifact_rows:
                        if not loc:
                            continue
                        resolved_loc = _resolve_safe(loc)
                        all_referenced_upload_paths.add(str(loc))
                        all_referenced_upload_paths.add(str(resolved_loc))
                        if state == "deleting":
                            all_protected_paths.add(resolved_loc)
                        if kind in ("generation_receipt", "generation_receipt_file") and (
                            state == "deleting"
                            or mid is None
                            or int(mid) in profile_live_media_ids
                        ):
                            all_protected_receipt_paths.add(resolved_loc)

                    profile_jobs = list(await session.scalars(select(GenerationJob)))
                    profile_unsettled_batches = _compute_unsettled_batch_ids(profile_jobs)
                    for job in profile_jobs:
                        fp = job.folder_path
                        params = job.parameters
                        if _is_retryable_or_active_job(job, profile_unsettled_batches):
                            if fp:
                                fp_resolved = _resolve_safe(fp)
                                all_active_job_dirs.add(fp_resolved)
                                all_referenced_upload_paths.add(str(fp))
                                all_referenced_upload_paths.add(str(fp_resolved))
                                if fp_resolved.is_relative_to(cache_dir_resolved):
                                    all_active_job_cache_paths.add(fp_resolved)
                            if params:
                                all_referenced_text_blobs.append(params)
                                try:
                                    parsed_params = json.loads(params)
                                except (ValueError, TypeError):
                                    parsed_params = None
                                if parsed_params is not None:
                                    _collect_paths_under_root(
                                        parsed_params,
                                        all_active_job_cache_paths,
                                        cache_dir_resolved,
                                    )
                        elif job.status == "completed" and params:
                            all_referenced_text_blobs.append(params)

                    for state_raw in await session.scalars(
                        select(ToolState.state).where(ToolState.state.is_not(None))
                    ):
                        if state_raw:
                            all_referenced_text_blobs.append(state_raw)

                    for doc_val in await session.scalars(
                        select(WorkspaceDoc.value).where(
                            WorkspaceDoc.deleted_at.is_(None),
                            WorkspaceDoc.value.is_not(None),
                        )
                    ):
                        if doc_val:
                            all_referenced_text_blobs.append(doc_val)

                    thumb_rows = (
                        await session.execute(
                            select(MediaThumbnailCache.media_id, MediaThumbnailCache.cache_path)
                        )
                    ).all()
                    for thumb_media_id, cache_path in thumb_rows:
                        if cache_path and int(thumb_media_id) in profile_live_media_ids:
                            all_live_thumbnail_cache_paths.add(_resolve_safe(cache_path))
        except Exception as exc:  # noqa: BLE001
            all_profiles_readable = False
            log.warning(
                "install privacy sweep could not read profile DB; deferring shared cleanup",
                profile=pid,
                error_type=type(exc).__name__,
            )

    if not all_profiles_readable:
        # Fail closed: do not purge shared caches or write install marker so cleanup
        # retries once all profile DBs are ready.
        return stats

    # 2. Root data dir pre-migration backups & legacy root prompt_programs.
    stats.pre_migration_removed = await asyncio.to_thread(
        _remove_pre_migration_backups, [data_dir]
    )
    stats.legacy_fluent_removed = await asyncio.to_thread(
        _remove_legacy_fluent_cache, data_dir, profile_ids=resolved_profile_ids
    )

    # 3. Purge pre-Phase-1/2 untracked derived cache directories under <cache_dir>,
    #    preserving files referenced by queued/active jobs or in-flight deletions,
    #    and retire flat legacy drag snapshots.
    protected_cache_paths = all_protected_paths | all_active_job_cache_paths
    (
        stats.cache_dirs_purged,
        stats.vision_jpegs_removed,
    ) = await asyncio.to_thread(
        _purge_untracked_cache_dirs,
        cache_dir,
        protected_paths=protected_cache_paths,
    )
    await asyncio.to_thread(purge_legacy_snapshots)

    # 4. Prune missing and orphaned MediaThumbnailCache rows across all profiles
    #    (covers purged cache dirs, expired drag_snapshots, missing thumbnails,
    #    and rows belonging to already-deleted media).
    for pid in resolved_profile_ids:
        db = registry.get_database(pid)
        profile_dir_resolved = _resolve_safe(app_dirs.get_profile_dir(pid))
        profile_live_media_ids = profile_live_media_ids_by_profile.get(pid, set())
        with ProfileScope(pid):
            async with db.async_session_maker() as session:
                thumb_rows = (
                    await session.execute(
                        select(MediaThumbnailCache.media_id, MediaThumbnailCache.cache_path)
                    )
                ).all()
                stale_thumbs: list[tuple[int, str]] = []
                for thumb_media_id, cache_path in thumb_rows:
                    mid_int = int(thumb_media_id)
                    is_orphan_media = mid_int not in profile_live_media_ids
                    if is_orphan_media:
                        if cache_path:
                            cp = Path(cache_path)
                            resolved_cp = _resolve_safe(cp)
                            if (
                                resolved_cp not in all_live_thumbnail_cache_paths
                                and not _is_protected(cp, protected_cache_paths)
                            ):
                                await asyncio.to_thread(
                                    _purge_orphan_thumbnail_cache_file,
                                    cp,
                                    cache_dir_resolved=cache_dir_resolved,
                                    profile_dir_resolved=profile_dir_resolved,
                                    drag_snapshot_root_resolved=drag_snapshot_root_resolved,
                                )
                        stale_thumbs.append((mid_int, str(cache_path)))
                    elif not cache_path or not Path(cache_path).exists():
                        stale_thumbs.append((mid_int, str(cache_path)))

                if stale_thumbs:
                    await session.execute(text("PRAGMA secure_delete = ON"))
                    for thumb_media_id, cache_path in stale_thumbs:
                        await session.execute(
                            delete(MediaThumbnailCache).where(
                                MediaThumbnailCache.media_id == thumb_media_id,
                                MediaThumbnailCache.cache_path == cache_path,
                            )
                        )
                    await session.commit()
                    stats.stale_thumbnail_cache_rows_removed += len(stale_thumbs)

            # Flush and truncate WAL for every profile DB before writing the
            # install marker so pre-delete thumbnail pages cannot linger in the
            # main database (including on retries after an earlier busy error).
            if stale_thumbs:
                await _vacuum_profile_db(db)
            else:
                await _checkpoint_profile_db(db)

    # 5. Orphaned legacy shared chat workspaces.
    stats.legacy_workspaces_removed = await asyncio.to_thread(
        _sweep_legacy_shared_workspaces,
        data_dir=data_dir,
        cache_dir=cache_dir,
        profile_ids=resolved_profile_ids,
        all_chat_ids=all_chat_ids,
        protected_paths=all_protected_paths,
    )

    # 6. Legacy shared flow runtime DBs & retired shared equation_store.
    (
        stats.legacy_flows_removed,
        stats.legacy_flow_dbs_scrubbed,
        stats.legacy_equation_store_retired,
    ) = await asyncio.to_thread(
        _sweep_legacy_shared_flows,
        data_dir=data_dir,
        profile_ids=resolved_profile_ids,
        all_flow_ids=all_flow_ids,
        all_live_media_ids=all_live_media_ids,
    )

    # 7. Shared .stp-receipts across <data_dir>, <cache_dir>, upload_directory,
    #    configured source folders, and legacy managed roots using the combined
    #    cross-profile allowlist so one profile never deletes another's receipts.
    upload_dir = Path(settings.get_upload_directory())
    shared_receipt_parents = [
        data_dir,
        cache_dir,
        upload_dir,
        *all_source_folders,
        *all_legacy_managed_roots,
    ]
    seen_receipt_roots: set[Path] = set()
    for parent in shared_receipt_parents:
        if _resolve_safe(parent) in all_active_job_dirs:
            continue
        rdir = parent / ".stp-receipts"
        rresolved = _resolve_safe(rdir)
        if rresolved in seen_receipt_roots:
            continue
        seen_receipt_roots.add(rresolved)
        stats.orphan_receipts_removed += await asyncio.to_thread(
            _sweep_receipts_dir, rdir, all_protected_receipt_paths
        )

    # 8. Orphaned files in settings.get_upload_directory().
    stats.orphan_uploads_removed = await asyncio.to_thread(
        _sweep_orphan_uploads,
        upload_dir=upload_dir,
        source_folders=all_source_folders,
        referenced_paths=all_referenced_upload_paths,
        referenced_text_blobs=all_referenced_text_blobs,
        protected_paths=all_protected_paths,
    )

    # 9. Persist install-level completion marker atomically.
    await asyncio.to_thread(_write_install_marker)

    log.info(
        "install-level privacy upgrade sweep completed",
        **{k: v for k, v in asdict(stats).items() if k != "skipped"},
    )
    return stats


async def run_privacy_upgrade_sweep(
    profile_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Run per-profile and install-level one-time privacy upgrade sweeps.

    Safe to call at startup: catches per-profile or install-level failures so
    startup never hangs or crashes, leaving markers unwritten on failure for
    automatic retry on the next launch.
    """
    from config import get_settings

    settings = get_settings()
    resolved_ids = (
        list(profile_ids)
        if profile_ids is not None
        else [p.id for p in settings.profiles]
    )

    profile_results: dict[str, ProfileSweepStats] = {}
    for pid in resolved_ids:
        try:
            profile_results[pid] = await run_privacy_upgrade_sweep_for_profile(pid)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "privacy upgrade sweep failed for profile (will retry next boot)",
                profile=pid,
                error_type=type(exc).__name__,
            )

    install_result: Optional[InstallSweepStats] = None
    try:
        install_result = await run_install_privacy_upgrade_sweep(profile_ids=resolved_ids)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "install-level privacy upgrade sweep failed (will retry next boot)",
            error_type=type(exc).__name__,
        )

    return {
        "profiles": profile_results,
        "install": install_result,
    }
