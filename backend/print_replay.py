"""Replaying an edited print's stack in the app, for work that starts on the server.

An edited print is the image editor's stack over a print base, and the
editor's compositor runs in the app. When the server re-renders the base (the
agent's ``draw.rerender``), it asks a connected app window to replay the stack
over the new render and send the pixels back. The first answer wins.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Optional

from core.logging import get_logger
from core.profile_context import get_current_profile
from utils.websocket import ws_manager

log = get_logger(__name__)

REPLAY_TIMEOUT_S = 120.0

# request id -> (profile id, future of PNG bytes)
_pending: dict[str, tuple[str, asyncio.Future]] = {}


class PrintReplayUnavailable(RuntimeError):
    """No app window replayed the edits."""


def _has_clients() -> bool:
    return bool(getattr(ws_manager, "_clients", None))


def ensure_window() -> None:
    """Fail before any work when no window could replay the edits."""
    if not _has_clients():
        raise PrintReplayUnavailable(
            "This print has edits from the image editor, and replaying them needs Stimma open in a window."
        )


async def replay_in_app(
    *,
    edited_media_id: int,
    base_media_id: int,
    timeout: float = REPLAY_TIMEOUT_S,
) -> bytes:
    """PNG bytes of ``edited_media_id``'s stack replayed over the print ``base_media_id``."""
    ensure_window()
    profile_id = get_current_profile()
    request_id = uuid.uuid4().hex
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _pending[request_id] = (profile_id, future)
    try:
        # A child task delivers now, even inside a caller that defers its broadcasts.
        await asyncio.create_task(ws_manager.broadcast(
            "print_replay_requested",
            {
                "request_id": request_id,
                "edited_media_id": int(edited_media_id),
                "base_media_id": int(base_media_id),
            },
        ))
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except asyncio.TimeoutError:
            raise PrintReplayUnavailable(
                "No Stimma window replayed this print's image-editor edits in time. Open the app and try again."
            ) from None
    finally:
        _pending.pop(request_id, None)


def _claim(request_id: str) -> Optional[asyncio.Future]:
    entry = _pending.get(request_id)
    if entry is None or entry[0] != get_current_profile() or entry[1].done():
        return None
    return entry[1]


def deliver(request_id: str, data: bytes) -> bool:
    """Hand a window's replay to the waiting request. False when nobody waits for it."""
    future = _claim(request_id)
    if future is None:
        return False
    future.set_result(data)
    return True


def fail(request_id: str, detail: str) -> bool:
    """A window could not replay the stack: stop waiting with its reason."""
    future = _claim(request_id)
    if future is None:
        return False
    future.set_exception(PrintReplayUnavailable(detail or "The edits could not be replayed."))
    return True
