"""Registry of connect sessions, so the routes can find one by id.

Providers own a session's work; the registry only remembers the session,
the task doing the work, and (for terminal sign-in) the terminal.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .base import Kind, Session

ACTIVE_PHASES = ("installing", "signing_in", "waiting_for_input")
KEEP_FINISHED_SECONDS = 3600


@dataclass
class Entry:
    session: Session
    created: float = field(default_factory=time.monotonic)
    finished: Optional[float] = None
    task: Optional[asyncio.Task] = None
    terminal: Any = None  # terminal.Terminal while a terminal sign-in runs
    state: dict = field(default_factory=dict)  # provider-private


_entries: dict[str, Entry] = {}


def register(session: Session) -> Entry:
    _prune()
    entry = _entries.get(session.id)
    if entry is None or entry.session is not session:
        entry = Entry(session=session)
        _entries[session.id] = entry
    return entry


def get(session_id: str) -> Optional[Entry]:
    return _entries.get(session_id)


def active(kind: Kind) -> Optional[Entry]:
    for entry in reversed(list(_entries.values())):
        if entry.session.kind == kind and entry.session.phase in ACTIVE_PHASES:
            return entry
    return None


def any_active(kind: Kind) -> bool:
    return active(kind) is not None


def finish(session: Session) -> None:
    entry = _entries.get(session.id)
    if entry and entry.finished is None:
        entry.finished = time.monotonic()


def _prune() -> None:
    now = time.monotonic()
    for sid, entry in list(_entries.items()):
        done = entry.session.phase not in ACTIVE_PHASES
        if done and now - (entry.finished or entry.created) > KEEP_FINISHED_SECONDS:
            _entries.pop(sid, None)


def clear() -> None:
    """Forget every session (tests)."""
    for entry in _entries.values():
        if entry.task and not entry.task.done():
            entry.task.cancel()
        if entry.terminal is not None:
            entry.terminal.close()
    _entries.clear()
