"""Harness sessions for a chat (``runtime_sessions``): which one to resume, and its transcript files.

A session is resumed only while it is bound to the same profile, connection,
sign-in home and known sign-in (an unknown one never matches), and the chat's
history up to its last turn is unchanged;
otherwise the next turn starts a new session seeded from the chat items.

Claude Code keeps a session as ``<config>/projects/<key of cwd>/<id>.jsonl``
plus a ``<id>/`` folder (tool-result copies, images). Deleting a chat or
profile removes exactly those files for every session id the chat used,
forks included; never a whole project folder (flow chats can share one).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Iterable, Optional

from sqlalchemy import select

from core.logging import get_logger

log = get_logger(__name__)


def binding(profile_id: str, provider_id: str, config_dir: str) -> str:
    """``config_dir`` carries the sign-in home and the sign-in it ran as (a driver's own key for both)."""
    return hashlib.sha256(f"{profile_id}|{provider_id}|{config_dir}".encode()).hexdigest()[:24]


def fingerprint(*, binding: str, program: str, declared: dict[str, str],
                model: Optional[str], effort: Optional[str]) -> str:
    """What a harness process was started with. A warm process is reused only while this is unchanged.

    The connection and sign-in home, the variables the connection declares,
    the program, and the model and effort all need a new process when they
    change. Kept in memory only.
    """
    body = json.dumps({"binding": binding, "program": program,
                       "env": sorted(declared.items()), "model": model, "effort": effort}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def config_dir(env: dict[str, str]) -> str:
    """Where Claude Code keeps its sessions for this environment: the folder it declares, Stimma's own."""
    if env.get("CLAUDE_CONFIG_DIR"):
        return env["CLAUDE_CONFIG_DIR"]
    from ai_connections.claude import provider as claude

    return str(claude.config_dir())


def transcript_files(config: str, cwd: str, session_id: str) -> list[str]:
    from claude_agent_sdk import project_key_for_directory

    folder = Path(config) / "projects" / project_key_for_directory(cwd)
    return [str(folder / f"{session_id}.jsonl"), str(folder / session_id)]


async def current(session, chat_id: int, driver: str = "claude"):
    from database import RuntimeSession
    return (await session.execute(
        select(RuntimeSession).where(RuntimeSession.chat_id == chat_id, RuntimeSession.driver == driver,
                                     RuntimeSession.state == "active", RuntimeSession.deleted_at.is_(None))
        .order_by(RuntimeSession.id.desc()).limit(1)
    )).scalar_one_or_none()


def add_files(row, paths: Iterable[str]) -> None:
    existing = json.loads(row.transcript_files or "[]")
    if not isinstance(existing, list):
        return  # another harness's record (an Antigravity row's store), not transcript files
    for path in paths:
        if path not in existing:
            existing.append(path)
    row.transcript_files = json.dumps(existing)


def _safe_to_remove(path: Path) -> bool:
    # Only a session's own file or folder, directly inside a projects/<key>/ folder.
    parts = path.parts
    return len(parts) >= 3 and parts[-3] == "projects" and path.name not in ("", ".", "..") and (
        path.suffix == ".jsonl" or len(path.name) >= 32)


async def remove_chat_transcripts(session, chat_id: int) -> int:
    """Delete the vendor transcript files of every session this chat used. Returns how many paths went."""
    from database import RuntimeSession

    # Antigravity's conversations live in agy's store; ``drivers.acp`` removes them.
    rows = (await session.execute(select(RuntimeSession).where(
        RuntimeSession.chat_id == chat_id, RuntimeSession.driver != "antigravity"))).scalars().all()
    removed = 0
    for row in rows:
        try:
            listed = json.loads(row.transcript_files or "[]")
        except ValueError:
            listed = []
        removed += remove_files(raw for raw in (listed if isinstance(listed, list) else []) if isinstance(raw, str))
        row.state = "closed"
        row.transcript_files = json.dumps([])
    return removed


def remove_files(paths: Iterable[str]) -> int:
    """Delete exactly these session files and folders (see ``transcript_files``). Returns how many went.

    Raises nothing: a path that can't go is logged and left.
    """
    removed = 0
    for raw in paths:
        path = Path(raw)
        if not _safe_to_remove(path):
            log.warning("not removing an unexpected transcript path")
            continue
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
                removed += 1
            elif path.exists() or path.is_symlink():
                os.unlink(path)
                removed += 1
        except OSError as exc:
            log.warning("couldn't remove a transcript file", error=type(exc).__name__)
    return removed


def needs_fresh(row, *, bind: str, revision: str) -> Optional[str]:
    """Why the stored session can't be resumed, or None when it can."""
    if row is None or not row.vendor_session_id:
        return "none"
    if not row.persist:
        return "not saved"  # recorded by an earlier build that kept no session
    if row.binding != bind:
        return "another connection"
    if row.transcript_revision != revision:
        return "history changed"
    return None
