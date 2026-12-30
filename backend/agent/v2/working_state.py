"""Small, explicit checkpoints for Python calls in one chat workspace."""

import json
import os
import stat
import tempfile
import threading
from collections.abc import MutableMapping
from pathlib import Path


MAX_BYTES = 256 * 1024
# Background runs can finish between foreground calls. Each assignment reads
# the latest file under the lock, so independent keys don't clobber each other.
_lock = threading.Lock()


class WorkingState(MutableMapping):
    """Each top-level assignment commits a JSON snapshot, even mid-run."""

    def __init__(self, workspace_dir):
        self._path = Path(workspace_dir) / "_state.json"

    def _read(self):
        path = self._path
        if path.is_symlink():
            raise ValueError("stimma.state needs a regular _state.json in this workspace")
        try:
            with open(path, "rb", opener=_open_state) as source:
                data = source.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return {}
        if len(data) > MAX_BYTES:
            raise ValueError("_state.json exceeds 256 KiB. Keep large data in separate workspace files.")
        try:
            values = json.loads(data)
            if isinstance(values, dict):
                return values
        except (ValueError, RecursionError):
            pass
        raise ValueError("Expected a JSON object in _state.json. Repair it before using stimma.state.")

    def _change(self, key, value, *, remove=False):
        if not isinstance(key, str) or not key.strip():
            raise TypeError("stimma.state keys must be nonempty strings")
        with _lock:
            values = self._read()
            if remove:
                del values[key]
            else:
                values[key] = value
            try:
                data = json.dumps(values, ensure_ascii=False, allow_nan=False).encode()
            except (TypeError, ValueError, RecursionError) as exc:
                raise TypeError("Store JSON values in stimma.state. Use media IDs or workspace paths for files.") from exc
            if len(data) > MAX_BYTES:
                raise ValueError("stimma.state holds up to 256 KiB. Save large data in separate workspace files.")
            if not remove:
                _validate_keys(value)
            tmp = tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False)
            try:
                with tmp:
                    tmp.write(data)
                os.replace(tmp.name, self._path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def __getitem__(self, key):
        return self._read()[key]

    def __setitem__(self, key, value):
        self._change(key, value)

    def __delitem__(self, key):
        self._change(key, None, remove=True)

    def __iter__(self):
        return iter(self._read())

    def __len__(self):
        return len(self._read())


def _validate_keys(value):
    # json.dumps would silently turn {1: ..., "1": ...} into one entry on read.
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("Use string keys in stimma.state, including in nested dicts. Use str(media_id) for ids.")
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return
    for child in value:
        _validate_keys(child)


def _open_state(path, flags):
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("stimma.state needs a regular _state.json in this workspace")
    return fd


def state_reminder(workspace_dir):
    """Show names only. Checkpoints may be large or include untrusted data."""
    try:
        keys = list(WorkingState(workspace_dir)._read())
    except (OSError, ValueError):
        return "stimma.state could not read _state.json."
    if not keys:
        return ""
    shown = ", ".join(repr(k[:48]) for k in keys[:8])
    return f"Saved in stimma.state (Python): {shown}" + (f" and {len(keys) - 8} more" if len(keys) > 8 else "")


async def recall(session, chat_id, match, *, limit, offset):
    """Read the original receipt without expanding the prompt or repeating a call.

    The transcript can be compacted. Its call must still exist and own this
    receipt in the current chat, including after a rewind or fresh start.
    """
    from sqlalchemy import case, func, or_, select
    from sqlalchemy.orm import aliased

    from agent_runtime.scoped import history_floor
    from database import Chat, ChatItem, RuntimeJob

    if isinstance(match, bool) or not isinstance(match, (str, int, type(None))):
        raise TypeError("recall takes a label substring, an integer run id, or no argument")
    if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 50 or offset < 0:
        raise ValueError("recall needs limit between 1 and 50 and offset >= 0")

    def field(column, name):
        return func.json_extract(func.iif(func.json_valid(column), column, "{}"), f"$.{name}")

    chat = await session.get(Chat, chat_id)
    if chat is None or chat.deleted_at is not None:
        raise ValueError("This chat is unavailable")
    label = func.coalesce(func.nullif(field(ChatItem.tool_args, "label"), ""), field(ChatItem.tool_args, "file_path"),
                          ChatItem.tool_name)
    job = RuntimeJob
    # The first block is the run's own output. Subsequent blocks can describe
    # other jobs. A detached run's own receipt only says it started. Get its
    # completion notice instead, even after the in-memory task has expired.
    notice = aliased(ChatItem)
    report = (
        select(notice.message_text)
        .where(
            notice.chat_id == chat_id, notice.id > ChatItem.id,
            notice.parent_item_id.is_(None), notice.item_type == "user_message",
            field(notice.item_metadata, "background_task.id") == job.bg_id,
            field(notice.item_metadata, "background_task.state").in_(("completed", "failed")),
        )
        .correlate(ChatItem, job).order_by(notice.id).limit(1).scalar_subquery()
    )
    output = case((job.bg_id.is_not(None), report), else_=field(job.receipt, "content[0].text"))
    one = isinstance(match, int)
    fields = [output] if one else [job.id, func.substr(label, 1, 120), func.length(output), job.bg_id]
    query = (
        select(*fields).select_from(ChatItem)
        .join(job, job.id == field(ChatItem.item_metadata, "runtime_job"))
        .where(
            ChatItem.chat_id == chat_id, ChatItem.id > history_floor(chat),
            ChatItem.parent_item_id.is_(None), ChatItem.item_type == "tool_call",
            ChatItem.tool_name.in_(("run_code", "run_file")),
            job.chat_id == chat_id, job.tool_use_id == ChatItem.tool_call_id, job.tool_name == ChatItem.tool_name,
            job.deleted_at.is_(None), job.state.in_(("done", "failed", "detached")), job.receipt.is_not(None),
        )
    )
    if one:
        text = await session.scalar(query.where(job.id == match))
        if isinstance(text, str):
            return text
        raise ValueError(f"No saved Python output for run {match} in this chat. Use await stimma.recall() for ids.")
    if match:
        query = query.where(or_(label.contains(match, autoescape=True), job.bg_id == match))
    rows = await session.execute(query.where(output.is_not(None)).order_by(job.id.desc()).limit(limit).offset(offset))
    return [{"id": run_id, "label": name, "chars": size, **({"task_id": task} if task else {})}
            for run_id, name, size, task in rows]
