"""What the chat routes, timers and background work call for runtime chats.

Each input is written in the caller's own transaction together with its
source (the user's message, the timer's or notification's chat item); the
actor is signaled only after that commits.
"""
from __future__ import annotations

import json
import uuid
from typing import Optional

from core.logging import get_logger

from . import inputs
from .routing import is_runtime_chat

log = get_logger(__name__)

__all__ = ["is_runtime_chat"]


def _profile() -> str:
    from core.profile_context import get_current_profile
    return get_current_profile()


def actor(chat_id: int, profile_id: Optional[str] = None):
    from .actor import actors
    return actors.get(profile_id or _profile(), chat_id)


def signal(chat_id: int, profile_id: Optional[str] = None) -> None:
    actor(chat_id, profile_id).signal()


def is_running(chat_id: int, profile_id: Optional[str] = None) -> bool:
    from .actor import actors
    found = actors.existing(profile_id or _profile(), chat_id)
    return bool(found and found.running)


def running_chat_ids(profile_id: Optional[str] = None) -> list[int]:
    from .actor import actors
    return actors.running_chat_ids(profile_id or _profile())


async def attach_media(session, chat, item, media_ids: Optional[list[int]]) -> None:
    """Copy media the user selected into the workspace and note it on their message."""
    if not media_ids:
        return
    from agent.v2.service import _copy_media_to_workspace

    copied = await _copy_media_to_workspace(media_ids, chat.id, session, chat.project_id)
    if copied:
        try:
            metadata = json.loads(item.item_metadata or "{}")
        except (TypeError, ValueError):
            metadata = {}
        metadata["workspace_files"] = copied
        item.item_metadata = json.dumps(metadata)


def enqueue_user(session, chat, item, *, artifact_context: Optional[dict] = None) -> None:
    """The user's message as the actor's input, in the transaction that saves the message (flushed item)."""
    payload = {"artifact_context": artifact_context} if artifact_context else {}
    session.add(inputs.new(chat.id, "user", f"item-{item.id}", payload, source_item_id=item.id))


async def continue_chat(chat_id: int, text: Optional[str] = None, profile_id: Optional[str] = None) -> None:
    """A turn with no new user message (retry after an error, an outside start)."""
    from database_registry import get_database_registry

    profile_id = profile_id or _profile()
    db = get_database_registry().get_database(profile_id)
    async with db.async_session_maker() as session:
        session.add(inputs.new(chat_id, "continuation", f"continue-{uuid.uuid4().hex}",
                               {"text": text or "Please respond to the conversation above."}))
        await session.commit()
    signal(chat_id, profile_id)


def add_notification(session, chat_id: int, note: dict):
    """A notification or timer message and its input, in the caller's transaction. Returns the item."""
    from database import ChatItem

    item = ChatItem(chat_id=chat_id, item_type="user_message", message_text=note["text"],
                    item_metadata=json.dumps(note.get("metadata") or {"background_task": note.get("task")}))
    session.add(item)
    task = note.get("task") or {}
    uid = f"note-{task.get('id') or 'x'}-{uuid.uuid4().hex[:12]}"
    row = inputs.new(chat_id, "notification", uid, {"text": note["text"]})
    session.add(row)
    return item, row


async def deliver_notification(chat_id: int, note: dict, ws_manager, *, wake: bool) -> None:
    from database_registry import get_database_registry

    profile_id = _profile()
    db = get_database_registry().get_database(profile_id)
    async with db.async_session_maker() as session:
        item, row = add_notification(session, chat_id, note)
        await session.flush()
        row.source_item_id = item.id
        await session.commit()
        await session.refresh(item)
    if ws_manager is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item.to_dict()})
    found = actor(chat_id, profile_id)
    if wake and not found.stopped:
        found.signal()


async def steer(chat_id: int, steer_id: str, payload: dict) -> bool:
    return await actor(chat_id).steer(steer_id, payload)


async def stop(chat_id: int, *, keep_generating: Optional[bool]) -> bool:
    return await actor(chat_id).stop(keep_generating=bool(keep_generating))


async def owns_stop(session, chat) -> bool:
    """Whether Stop goes to this chat's actor: the owner of the turn running now, not the chat's model now.

    The user can switch the chat's model while a turn runs; Stop still has to
    reach whichever loop is running it.
    """
    if is_running(chat.id):
        return True
    from agent.v2.service import get_active_task, is_execution_active

    task = get_active_task(chat.id)
    if is_execution_active(chat.id) or (task is not None and not task.done()):
        return False  # Stimma's own loop is running this chat
    from .admission import open_pause
    if await open_pause(session, chat.id) is not None:
        return True  # paused for the user inside a runtime turn
    return await is_runtime_chat(session, chat)


async def open_pause_for(session, chat_id: int, tool_use_id: Optional[str]):
    from .admission import open_pause
    pause = await open_pause(session, chat_id)
    if pause is None or (tool_use_id and pause.tool_use_id != tool_use_id):
        return None
    return pause


async def answer(session, ws_manager, chat, pause, request_item_id: Optional[int], response: dict) -> None:
    from .answers import record

    starts = await record(session, ws_manager, chat, pause, request_item_id, response)
    if starts:
        signal(chat.id)
    else:
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat.id, "reason": "completed"})


async def forget_chats(session, chat_ids: list[int], profile_id: Optional[str] = None) -> None:
    """Chats deleted: stop their actors, revoke their tokens, remove their Claude transcripts."""
    from .actor import actors
    from .sessions import remove_chat_transcripts

    profile_id = profile_id or _profile()
    for chat_id in chat_ids:
        try:
            await actors.forget(profile_id, chat_id)
            await remove_chat_transcripts(session, chat_id)
            await inputs.drop_chat(session, chat_id)
        except Exception:  # noqa: BLE001 - deletion goes on regardless
            log.exception("couldn't clear a deleted chat's runtime state")
