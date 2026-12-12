"""Reconcile chat attachment copies before their media descriptors disappear."""

import asyncio
import hashlib
import json
import tempfile
from pathlib import Path

from sqlalchemy import select

import app_dirs
from agent.v2.workspace import _chat_workspace_path
from agent_runtime import inputs
from core.profile_context import get_current_profile
from database import Chat, ChatItem, MediaItem, RuntimeInput


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _clean_copy(workspace, filename, sources, *, legacy):
    from agent.v2.service import _workspace_safe_filename

    # Only regular top-level files created by the attachment copier. Element
    # checkouts and other directories are independently editable work.
    root = app_dirs.get_profile_dir(profile_id=get_current_profile())
    path = workspace / filename
    if (
        any(p.is_symlink() for p in path.parents if p.is_relative_to(root))
        or path.is_symlink()
        or not path.is_file()
    ):
        return
    before = path.stat()
    if legacy:
        # Old steers have no fingerprint once the original has gone. Keep
        # possible edits recoverable, outside the agent's working directory.
        recovery = Path(tempfile.mkdtemp(prefix="recovered-attachment-", dir=root))
        path.rename(recovery / filename)
        return
    digest = _digest(path)
    for source, file_hash in sources:
        if not source or _workspace_safe_filename(Path(source).name) != filename:
            continue
        if digest != file_hash and not (
            Path(source).is_file() and _digest(Path(source)) == digest
        ):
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
    protected = set()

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
                protected.add((chat_id, str(Path(ref["path"]))))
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
                        protected.add((chat_id, name))
                    elif not legacy or steer:
                        copies.setdefault((chat_id, name), set()).add(mid)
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
    for chat_id, name in copies.keys() - protected:
        if chat_id in projects:
            await asyncio.to_thread(
                _clean_copy,
                _chat_workspace_path(chat_id, projects[chat_id]),
                name,
                [sources[mid] for mid in copies[chat_id, name] if mid in sources],
                legacy=legacy,
            )
