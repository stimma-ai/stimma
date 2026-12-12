"""Reconcile chat attachment copies before their media descriptors disappear."""

import asyncio
import shutil
import json
import tempfile
from pathlib import Path

from sqlalchemy import select

import app_dirs
from agent.v2.workspace import _chat_workspace_path, get_legacy_chat_workspace_dir
from utils.workspace_copy import workspace_digest
from agent_runtime import inputs
from core.profile_context import get_current_profile
from database import Chat, ChatItem, MediaItem, RuntimeInput


def _clean_copy(chat_id, project_id, filename, sources, refs, *, legacy):
    from agent.v2.service import _workspace_safe_filename

    # Only regular top-level files created by the attachment copier. Element
    # checkouts and other directories are independently editable work.
    root = app_dirs.get_profile_dir(profile_id=get_current_profile())
    workspace = _chat_workspace_path(chat_id, project_id)
    boundary = root
    if project_id is None and not workspace.exists():
        workspace = get_legacy_chat_workspace_dir(chat_id)
        boundary = app_dirs.get_cache_dir()
    path = workspace / filename
    if (
        any(p.is_symlink() for p in path.parents if p.is_relative_to(boundary))
        or path.is_symlink()
        or not path.is_file()
    ):
        return
    for name in refs:
        try:
            ref = (workspace / name).resolve(strict=True)
            if ref.is_relative_to(workspace.resolve()) and ref.samefile(path):
                return
        except (OSError, RuntimeError, ValueError):
            continue
    before = path.stat()
    if legacy:
        # Old steers have no fingerprint once the original has gone. Keep
        # possible edits recoverable, outside the agent's working directory.
        recovery = Path(tempfile.mkdtemp(prefix="recovered-attachment-", dir=root))
        shutil.move(path, recovery / filename)
        return
    digest = workspace_digest(path)
    for source, file_hash in sources:
        if not source or _workspace_safe_filename(Path(source).name) != filename:
            continue
        if digest != file_hash:
            continue
        after = path.stat()
        if before.st_ino == after.st_ino and before.st_ctime_ns == after.st_ctime_ns:
            path.unlink()
        return


async def scrub_chat_attachments(session, deleted_ids: set[int] | None = None):
    """Use missing media on upgrade, explicit permanent deletions otherwise."""
    legacy = deleted_ids is None
    live = set(await session.scalars(select(MediaItem.id))) if legacy else set()
    copies = {}
    protected = {}

    def deleted(mid):
        return isinstance(mid, int) and (
            mid not in live if legacy else mid in deleted_ids
        )

    def scrub(chat_id, data, *, queue=False, steer=False):
        if not isinstance(data, dict):
            return False
        changed = False
        refs = data.get("workspace_refs")
        for ref in refs if isinstance(refs, list) else ():
            if (
                isinstance(ref, dict)
                and ref.get("root", "chat") == "chat"
                and isinstance(ref.get("path"), str)
            ):
                protected.setdefault(chat_id, set()).add(ref["path"])
        for key in ("workspace_files", "attachments"):
            entries = data.get(key)
            if not isinstance(entries, list):
                continue
            kept = []
            for entry in entries:
                if not isinstance(entry, dict):
                    kept.append(entry)
                    continue
                mid = entry.get("media_id")
                name = entry.get("filename")
                if (
                    key == "workspace_files"
                    and isinstance(name, str)
                    and name not in ("", "..")
                    and "\x00" not in name
                    and Path(name).name == name
                ):
                    if not deleted(mid):
                        protected.setdefault(chat_id, set()).add(name)
                    elif not legacy or steer:
                        copies.setdefault((chat_id, name), []).append(
                            (mid, entry.get("copy_sha256"))
                        )
                if deleted(mid):
                    changed = True
                    if not queue:
                        kept.append({"deleted": True})
                    continue
                ids = entry.get("source_media_ids")
                if isinstance(ids, list) and any(map(deleted, ids)):
                    entry["source_media_ids"] = [i for i in ids if not deleted(i)]
                    changed = True
                kept.append(entry)
            data[key] = kept
        return changed

    for row in await session.scalars(
        select(RuntimeInput).where(
            RuntimeInput.kind.in_(("steer", "followup", "user", "owner"))
        )
    ):
        data = inputs.payload(row)
        changed = scrub(row.chat_id, data, queue=True, steer=row.kind == "steer")
        changed |= scrub(row.chat_id, data.get("item_metadata"), queue=True)
        ids = data.get("selected_media_ids")
        if isinstance(ids, list) and any(map(deleted, ids)):
            data["selected_media_ids"] = [i for i in ids if not deleted(i)]
            changed = True
        if changed:
            row.payload = json.dumps(data)
            inputs.bump_queue_version(row.chat_id)

    for item in await session.scalars(
        select(ChatItem).where(
            ChatItem.item_type == "user_message", ChatItem.item_metadata.is_not(None)
        )
    ):
        try:
            meta = json.loads(item.item_metadata)
        except (ValueError, TypeError):
            continue
        if scrub(item.chat_id, meta):
            item.item_metadata = json.dumps(meta)

    if not copies:
        return
    sources = {}
    if not legacy:
        sources = {
            mid: (path, digest)
            for mid, path, digest in await session.execute(
                select(MediaItem.id, MediaItem.file_path, MediaItem.file_hash).where(
                    MediaItem.id.in_(deleted_ids)
                )
            )
        }
    projects = dict((await session.execute(select(Chat.id, Chat.project_id))).all())
    for (chat_id, name), entries in copies.items():
        if chat_id in projects:
            await asyncio.to_thread(
                _clean_copy,
                chat_id,
                projects[chat_id],
                name,
                [
                    (sources[mid][0], fingerprint or sources[mid][1])
                    for mid, fingerprint in entries
                    if mid in sources
                ],
                protected.get(chat_id, ()),
                legacy=legacy,
            )
