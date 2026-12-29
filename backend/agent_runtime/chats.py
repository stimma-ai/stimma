"""What the chat routes, timers and background work call for runtime chats.

Each input is written in the caller's own transaction together with its
source (the user's message, the timer's or notification's chat item); the
actor is signaled only after that commits.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Optional

from core.logging import get_logger

from . import chat_tasks, inputs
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


def add_notification(session, chat_id: int, note: dict, *, kind: str = "notification"):
    """A notification or timer message and its input, in the caller's transaction. Returns the item.

    ``kind="wake"`` for a timer: the agent's own plan to keep going, which starts a turn even while a
    failure holds the chat's inputs.
    """
    from database import ChatItem

    item = ChatItem(chat_id=chat_id, item_type="user_message", message_text=note["text"],
                    item_metadata=json.dumps(note.get("metadata") or {"background_task": note.get("task")}))
    session.add(item)
    task = note.get("task") or {}
    uid = f"note-{task.get('id') or 'x'}-{uuid.uuid4().hex[:12]}"
    row = inputs.new(chat_id, kind, uid, {"text": note["text"]})
    session.add(row)
    return item, row


async def deliver_notification(chat_id: int, note: dict, ws_manager, *, wake: bool, kept: bool = False) -> None:
    """Save a finished background task's notification; with ``wake``, start a turn on it.

    ``kept``: the task was kept going past a Stop, so it wakes the stopped chat too.
    """
    from database_registry import get_database_registry

    profile_id = _profile()
    db = get_database_registry().get_database(profile_id)
    async with db.async_session_maker() as session:
        item, row = add_notification(session, chat_id, note)
        await session.flush()
        row.source_item_id = item.id
        if not wake and (note.get("task") or {}).get("stopped"):
            await chat_tasks.background_stopped(session, chat_id, row)
        await session.commit()
        await session.refresh(item)
    if ws_manager is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item.to_dict()})
    found = actor(chat_id, profile_id)
    if wake and kept:
        await found.wake_after_kept()
    elif wake and not found.stopped:
        found.signal()


async def steer(chat_id: int, steer_id: str, payload: dict) -> bool:
    return await actor(chat_id).steer(steer_id, payload)


async def get_queue(session, chat_id: int) -> list[dict]:
    return await inputs.queue_snapshot(session, chat_id)


async def get_queue_item_states(session, chat_id: int, input_uids: list[str]) -> dict[str, dict[str, Optional[str]]]:
    return await inputs.input_states(session, chat_id, input_uids)


async def enqueue(chat_id: int, payload: dict, *, mode: str = "queue", input_uid: Optional[str] = None) -> dict:
    return await actor(chat_id).enqueue(payload, mode=mode, input_uid=input_uid)


async def edit_queued(
    chat_id: int,
    input_uid: str,
    *,
    message_text: Optional[str] = None,
    item_metadata: Optional[dict] = None,
    update_attachments: bool = False,
    selected_media_ids: Optional[list[int]] = None,
    update_selected_media: bool = False,
    artifact_context: Optional[dict] = None,
    update_artifact_context: bool = False,
) -> dict:
    return await actor(chat_id).edit_queued(
        input_uid,
        message_text=message_text,
        item_metadata=item_metadata,
        update_attachments=update_attachments,
        selected_media_ids=selected_media_ids,
        update_selected_media=update_selected_media,
        artifact_context=artifact_context,
        update_artifact_context=update_artifact_context,
    )


async def delete_queued(
    chat_id: int,
    input_uid: str,
    *,
    recall: bool = False,
    recall_token: Optional[str] = None,
) -> dict:
    return await actor(chat_id).delete_queued(input_uid, recall=recall, recall_token=recall_token)


async def reorder_queued(chat_id: int, ordered_ids: list[str]) -> dict:
    return await actor(chat_id).reorder_queued(ordered_ids)


async def promote_queued_to_steer(chat_id: int, input_uid: str) -> dict:
    return await actor(chat_id).promote_queued_to_steer(input_uid)


async def restart(
    chat_id: int,
    *,
    input_uid: Optional[str] = None,
    payload: Optional[dict] = None,
    keep_generating: bool = False,
) -> dict:
    return await actor(chat_id).restart(
        input_uid=input_uid,
        payload=payload,
        keep_generating=keep_generating,
    )


async def stop(chat_id: int, *, keep_generating: Optional[bool]) -> bool:
    return await actor(chat_id).stop(keep_generating=bool(keep_generating))


async def owns_stop(session, chat, profile_id: Optional[str] = None) -> bool:
    """Whether Stop (or the desktop's abort) goes to this chat's actor: the owner of the turn running now.

    Not the chat's model now: the user can switch it while a turn runs, and
    Stop still has to reach whichever loop is running it.
    """
    if is_running(chat.id, profile_id):
        return True
    if _legacy_loop_running(chat.id):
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
    elif not chat.parent_chat_id or not await chat_tasks.removed_pause(session, chat.id, pause.id, "Permission declined."):
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat.id, "reason": "completed"})


async def end_actors(chat_ids: list[int], profile_id: Optional[str] = None) -> list[int]:
    """Chats about to be deleted: stop their actors and wait for their loops. Returns the chats still running.

    Call it before the deletion writes anything, and again after it commits
    (for a turn a message started meanwhile): a running actor's Stop writes on
    its own connection, which waits for (and times out behind) a transaction
    that already holds the database's write lock. A chat returned here must
    not be deleted yet.
    """
    from .actor import actors

    from core.profile_context import ProfileScope
    profile_id = profile_id or _profile()
    running = []
    for chat_id in chat_ids:
        try:
            with ProfileScope(profile_id):
                if await actors.forget(profile_id, chat_id):
                    await chat_tasks.stopped(chat_id)
                else:
                    running.append(chat_id)
        except Exception:  # noqa: BLE001 - reported as still running: the deletion waits
            log.exception("couldn't end a deleted chat's actor")
            running.append(chat_id)
    return running


async def after_deleted(chat_ids: list[int], profile_id: Optional[str] = None) -> None:
    """Once the deletion has committed: end any actor a message started meanwhile (its next turn sees the
    deletion), and remove the chats' Antigravity conversations in the background."""
    profile_id = profile_id or _profile()
    if not chat_ids:
        return
    await end_actors(chat_ids, profile_id)
    from .drivers.acp import remove_later
    remove_later(profile_id, chat_ids)


async def forget_chats(session, chat_ids: list[int], profile_id: Optional[str] = None) -> None:
    """Chats deleted (their actors ended by :func:`end_actors`): revoke their tokens, remove their transcripts.

    In the deletion's transaction. Antigravity's conversations are only
    marked here; :func:`after_deleted` removes them once it commits.
    """
    from .mcp.grants import grants
    from .sessions import remove_chat_transcripts

    profile_id = profile_id or _profile()
    await chat_tasks.forget(session, chat_ids)
    for chat_id in chat_ids:
        try:
            grants.revoke_chat(profile_id, chat_id, include_ephemeral=True)
            await remove_chat_transcripts(session, chat_id)
            from .drivers.acp import remove_conversations
            await remove_conversations(session, chat_id)
            await inputs.drop_chat(session, chat_id)
        except Exception:  # noqa: BLE001 - deletion goes on regardless
            log.exception("couldn't clear a deleted chat's runtime state")


async def wait_idle(chat_id: int, profile_id: Optional[str] = None) -> None:
    """Until the chat's actor has nothing left to do (idle, or waiting on the user).

    Waiting is never a claim on the turn: a caller canceled while it waits
    (an outside job taken over from the desktop) leaves the turn running.
    """
    found = actor(chat_id, profile_id)
    while found.task is not None and not found.task.done():
        await asyncio.shield(found.task)


async def start_outside_turn(session, chat, *, media_ids: Optional[list[int]] = None,
                             artifact_context: Optional[dict] = None, profile_id: Optional[str] = None) -> None:
    """A turn for the chat's newest user message, written by an outside start; waits until it's done.

    The message is already saved; its input is added once (deduped by the
    item), and the actor takes it like any other message.
    """
    from sqlalchemy import select

    from database import ChatItem

    profile_id = profile_id or _profile()
    item = (await session.execute(select(ChatItem).where(
        ChatItem.chat_id == chat.id, ChatItem.item_type == "user_message")
        .order_by(ChatItem.id.desc()).limit(1))).scalar_one_or_none()
    if item is not None and not await inputs.exists(session, chat.id, f"item-{item.id}"):
        await attach_media(session, chat, item, media_ids)
        enqueue_user(session, chat, item, artifact_context=artifact_context)
        await session.commit()
    elif item is None:
        session.add(inputs.new(chat.id, "continuation", f"continue-{uuid.uuid4().hex}",
                               {"text": "Please respond to the conversation above."}))
        await session.commit()
    signal(chat.id, profile_id)
    await wait_idle(chat.id, profile_id)


ABORT_WAIT_SECONDS = 20.0
JOB_SETTLE_SECONDS = 5.0


def _legacy_loop_running(chat_id: int) -> bool:
    from agent.v2.service import get_active_task, is_execution_active

    task = get_active_task(chat_id)
    return is_execution_active(chat_id) or (task is not None and not task.done())


async def abort(session, chat, *, profile_id: Optional[str] = None) -> Optional[bool]:
    """The desktop's abort (sent before it edits or replays the conversation): a hard stop.

    It goes to whoever runs the chat's turn now. Returns None when that is
    Stimma's own loop (the caller aborts it); otherwise stops the chat's
    actor (running jobs are killed, open cards resolve as interrupted) and
    returns True once its turn has ended, False if it didn't end in time.
    """
    profile_id = profile_id or _profile()
    if not await owns_stop(session, chat, profile_id):
        return None
    owner = actor(chat.id, profile_id)
    await owner.stop(keep_generating=False, stop_marker=False)
    try:
        async with asyncio.timeout(ABORT_WAIT_SECONDS):
            while owner.turn is not None:
                await asyncio.shield(owner.turn_done.wait())
                await asyncio.sleep(0)
    except TimeoutError:
        log.warning("a chat turn didn't stop after abort", chat=chat.id)
        return False
    # Killed jobs write their receipts from their own tasks, which can finish
    # after the turn: give them a moment so the edit or replay that follows
    # doesn't see one still running. A slow one doesn't fail the abort.
    from .ledger import ledger
    jobs = [run.task for run in ledger.running_for_chat(owner.key)]
    if jobs:
        await asyncio.wait(jobs, timeout=JOB_SETTLE_SECONDS)
    return True
