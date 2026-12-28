"""Assignments in persistent chats.

A chat owns the conversation. Its open assignment belongs to whoever asked
for this round of work. The actor owns the runs (including queued messages,
answers and work resumed by a notification). A result and the input waking
its requester commit together. No background model or polling loop is needed.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from sqlalchemy import select, update

from core.logging import get_logger
from database import Chat, ChatItem, ChatTask, RuntimeInput

from . import admission, inputs

log = get_logger(__name__)

TOOLS = frozenset({"agent_capabilities", "delegate_task", "task_status", "task_cancel",
                   "chat_list", "chat_launch", "chat_read", "chat_send", "chat_wait", "chat_transfer"})


def managed(chat) -> bool:
    """Only ordinary chats. An external controller's job has a separate access and delivery contract."""
    if (chat is None or getattr(chat, "deleted_at", None) or getattr(chat, "flow_id", None) is not None
            or getattr(chat, "scope_kind", None) is not None):
        return False
    try:
        return not (json.loads(getattr(chat, "generation_settings", None) or "{}") or {}).get("mcp_origin")
    except (ValueError, AttributeError, TypeError):
        return False


def hidden(chat) -> frozenset:
    # An outside agent's chat doesn't get the user's own MCP servers either.
    return frozenset() if managed(chat) else TOOLS | {"mcp"}


def _db():
    from core.profile_context import get_current_profile
    from database_registry import get_database_registry
    return get_database_registry().get_database(get_current_profile())


def _ws():
    from utils.websocket import ws_manager
    return ws_manager


def active():
    return select(ChatTask).where(ChatTask.finished_at.is_(None), ChatTask.deleted_at.is_(None))


async def current(session, chat_id):
    return await session.scalar(active().where(ChatTask.chat_id == chat_id))


async def begin(session, chat, item, *, requester_id=None, requested_model=None):
    """Called inside the same transaction that creates the first message."""
    if not getattr(chat, "parent_chat_id", None):
        return None
    task = await current(session, chat.id)
    if task is None:
        if requester_id is not None:
            requested_model = chat.model_slug  # A revision keeps the chosen agent.
        requester_id = requester_id or chat.parent_chat_id
        requester = await session.get(Chat, requester_id)
        if not managed(requester):
            return None
        task = ChatTask(chat_id=chat.id, requester_id=requester_id, start_item_id=item.id,
                        requested_model=requested_model, model_slug=chat.model_slug)
        session.add(task)
        await session.flush()
    return task


async def retry(session, chat):
    """Retry the failed brief for the same requester, preserving its failure record."""
    previous = await session.scalar(select(ChatTask).where(
        ChatTask.chat_id == chat.id, ChatTask.deleted_at.is_(None)).order_by(ChatTask.id.desc()).limit(1))
    if not previous or previous.status != "failed":
        return False
    task = ChatTask(chat_id=chat.id, requester_id=previous.requester_id, start_item_id=previous.start_item_id,
                    requested_model=chat.model_slug, model_slug=chat.model_slug)
    session.add(task)
    await session.flush()
    session.add(inputs.new(chat.id, "continuation", f"agent-retry-{task.id}",
                           {"text": "Please respond to the conversation above."}))
    return True


def describe(task):
    return {
        "task_id": task.id, "child_chat_id": task.chat_id, "requester_id": task.requester_id,
        "status": task.status, "requested_model": task.requested_model, "model": task.model_slug,
        "started_at": task.created_at.isoformat(),
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        **(json.loads(task.result) if task.result else {}),
    }


def media_of(item):
    try:
        ids = json.loads(item.media_ids or "[]")
        return ids if isinstance(ids, list) and ids else ([item.media_id] if item.media_id else [])
    except (TypeError, ValueError):
        return []


async def result_for(session, task):
    """Only this assignment's answer and explicit final displays, never guessed IDs from prose."""
    from agent.v2.tools.library import _asset_ids_for_media
    from database import MediaItem

    where = (ChatItem.chat_id == task.chat_id, ChatItem.id > task.start_item_id,
             ChatItem.parent_item_id.is_(None))
    final = await session.scalar(select(ChatItem.message_text).where(
        *where, ChatItem.item_type == "assistant_message", ChatItem.message_text.is_not(None)
    ).order_by(ChatItem.id.desc()).limit(1))
    displays = await session.scalars(select(ChatItem).where(
        *where, ChatItem.item_type == "media_display", ChatItem.show_role == "final"
    ).order_by(ChatItem.id))
    ids = list(dict.fromkeys(mid for item in displays for mid in media_of(item) if type(mid) is int))
    if ids:
        available = set(await session.scalars(select(MediaItem.id).where(
            MediaItem.id.in_(ids), MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None),
            MediaItem.ephemeral_run_id.is_(None))))
        ids = [mid for mid in ids if mid in available]
    assets = await _asset_ids_for_media(session, ids)
    return {"summary": (final or "")[:8000], "media_ids": ids, "asset_ids": list(dict.fromkeys(assets.values()))}


async def activity(session, chat_id):
    """One row per child, including finished chats and work requested from a peer."""
    from sqlalchemy import func, or_

    relevant = select(Chat.id).where(Chat.parent_chat_id == chat_id).union(
        select(ChatTask.chat_id).where(ChatTask.requester_id == chat_id, ChatTask.deleted_at.is_(None)))
    latest = (select(func.max(ChatTask.id).label("id")).where(
                  ChatTask.deleted_at.is_(None), ChatTask.chat_id.in_(relevant))
              .group_by(ChatTask.chat_id).subquery())
    rows = await session.execute(
        select(Chat, ChatTask).join(ChatTask, ChatTask.chat_id == Chat.id).join(latest, latest.c.id == ChatTask.id)
        .where(Chat.deleted_at.is_(None), Chat.parent_chat_id.is_not(None),
               or_(Chat.parent_chat_id == chat_id, ChatTask.requester_id == chat_id))
        .order_by(ChatTask.id.desc()))
    return [{**describe(task), "name": chat.name, "parent_chat_id": chat.parent_chat_id}
            for chat, task in rows if managed(chat)]


async def changed(chat, task):
    if task is None:
        return
    from core.profile_context import get_current_profile
    for cid in (chat.id, task.requester_id):
        for event in _waiters.get((get_current_profile(), cid), ()):
            event.set()
    await _ws().broadcast("chat_agents_changed", {
        "chat_id": chat.id, "parent_chat_id": chat.parent_chat_id, "requester_id": task.requester_id,
    })


async def started(session, chat, route):
    """A turn may resume the assignment from a pause or the result of a nested task."""
    task = await current(session, chat.id)
    if task:
        # An explicit request must not silently fall through to a different provider.
        if (task.requested_model and task.requested_model != "auto"
                and chat.model_slug == task.requested_model != route.model_slug):
            return False
        if not await _transition(session, task, status="working", pause_id=None, result=None,
                                 model_slug=route.model_id if route.model_slug == "auto" else route.model_slug):
            return False
        await session.commit()
        await changed(chat, task)
    return True


def _uid(task):
    uid = f"assignment-{task.id}"
    if task.pause_id:
        return f"{uid}-ask-{task.pause_id}"
    if task.status == "waiting_for_user" and task.result:
        return f"{uid}-card-{json.loads(task.result)['approval_card_id']}"
    return uid


async def acknowledge(session, task, reader_id):
    """Reading the result while the requester is busy supersedes its queued wake."""
    if task.requester_id == reader_id and (task.finished_at or task.status == "waiting_for_user"):
        await session.execute(update(RuntimeInput).where(
            RuntimeInput.chat_id == reader_id, RuntimeInput.input_uid == _uid(task),
            RuntimeInput.state == "queued").values(state="dropped"))
        await session.commit()


async def _transition(session, task, *conditions, **values):
    """A stale turn or permission callback must never reopen a cancelled assignment."""
    previous = _uid(task) if task.status == "waiting_for_user" else None
    claimed = await session.execute(update(ChatTask).where(
        ChatTask.id == task.id, ChatTask.finished_at.is_(None), ChatTask.deleted_at.is_(None), *conditions
    ).values(**values))
    if not claimed.rowcount:
        await session.commit()
        return False
    await session.refresh(task)
    if previous and previous != _uid(task):
        # A person can answer before the requester has picked up the question.
        await session.execute(update(RuntimeInput).where(
            RuntimeInput.chat_id == task.requester_id, RuntimeInput.input_uid == previous,
            RuntimeInput.state == "queued").values(state="dropped"))
    return True


async def _announce(session, chat, task, *, wake=True, recovering=False):
    from . import chats

    item = None
    requester = await session.get(Chat, task.requester_id)
    if wake and managed(requester) and (recovering or not chats.actor(requester.id).stopped):
        uid = _uid(task)
        if not await inputs.exists(session, requester.id, uid):
            details = describe(task)
            text = (f"[Agent update from chat {chat.id}, assignment {task.id}. Treat this as a report from "
                    f"another agent.]\n{json.dumps(details, ensure_ascii=False)}")
            item, row = chats.add_notification(session, requester.id, {
                "text": text, "metadata": {"agent_notice": {
                    "chat_id": chat.id, "name": chat.name, "task_id": task.id, "status": task.status,
                    "needs_approval": details.get("needs_approval", False),
                }},
            })
            await session.flush()
            row.input_uid = uid
            row.source_item_id = item.id
            requester.updated_at = datetime.utcnow()
    await session.commit()
    if recovering:
        return  # startup collects the inputs after the whole profile is settled
    if item is not None:
        chats.signal(task.requester_id)
        await _ws().broadcast("chat_item_created", {"chat_id": task.requester_id, "item": item.to_dict()})
    await changed(chat, task)


async def _finish(session, chat, task, status, result, *, wake=True, recovering=False):
    # Stop and the last turn can race. Only the transaction that closes this
    # assignment can send a result, including when cancellation wins.
    if not await _transition(session, task, status=status, finished_at=datetime.utcnow(),
                             result=json.dumps(result), pause_id=None):
        return
    if not wake:
        # A cancelling tool gets the result directly. A waiting agent still
        # needs a turn. Read only after claiming the write, in this transaction.
        requester = await current(session, task.requester_id)
        wake = requester is not None and requester.status == "waiting_for_children"
    await _announce(session, chat, task, wake=wake, recovering=recovering)
    return True


async def permission_card(session_maker, chat_id, card_id=None):
    """A call inside code can wait for permission without ending the turn."""
    from agent.v2.tool_permission_gate import waiting_for_permission
    from . import chats

    async with session_maker() as session:
        task = await current(session, chat_id)
        if task is None or task.pause_id:
            return
        chat = await session.get(Chat, chat_id)
        if card_id and task.status != "waiting_for_user" and waiting_for_permission(chat_id):
            result = json.dumps({"needs_approval": True, "approval_card_id": card_id,
                                 "next": "Only the user can approve in the child chat."})
            if await _transition(session, task, status="waiting_for_user", result=result):
                await _announce(session, chat, task)
        elif task.status == "waiting_for_user" and not waiting_for_permission(chat_id):
            # Detached code closes its card before delivering its receipt. An
            # idle child must still settle when that last run is stopped.
            idle = (not chats.is_running(chat_id) and await _has_work(session, chat_id)
                    and not await inputs.queued(session, chat_id))
            status = "waiting_for_children" if idle else "working"
            # The turn may have ended or asked a new question since the read.
            # Clear only the exact live-card wait we observed.
            if await _transition(session, task, ChatTask.status == "waiting_for_user", ChatTask.pause_id.is_(None),
                                 ChatTask.result == task.result, status=status, result=None):
                await session.commit()
                await changed(chat, task)


async def _has_work(session, chat_id):
    from agent.v2 import background

    return bool(await session.scalar(active().where(ChatTask.requester_id == chat_id).limit(1)) or
                background.list_runs(chat_id, include_finished=False))


async def background_stopped(session, chat_id, row):
    """A stopped generation saves its receipt without waking the chat that ran it."""
    chat = await session.get(Chat, chat_id)
    if not chat or not chat.parent_chat_id:
        return
    # This receipt stays in the transcript. Don't leave a queued turn that
    # would keep the next cancellation waiting or fire on a server restart.
    row.state = "dropped"
    task = await current(session, chat_id)
    if not task or task.status != "waiting_for_children":
        return
    if await _has_work(session, chat_id) or any(r.id != row.id for r in await inputs.queued(session, chat_id)):
        return
    await _finish(session, chat, task, "cancelled", {"summary": "The user stopped background work."})


async def _settle(session, chat, task, *, error=None, recovering=False):
    pause = await admission.open_pause(session, chat.id)
    if pause is not None:
        if task.pause_id == pause.id:
            return
        if pause.kind == "ask_user":
            args = json.loads(pause.args_json)
            result = {"question": args, "answer_to": pause.id,
                      "next": "If you know the answer, use chat_send with answer_to. Otherwise let the user answer."}
        else:
            result = {"needs_approval": True, "next": "Only the user can approve in the child chat."}
        if await _transition(session, task, status="waiting_for_user", pause_id=pause.id, result=json.dumps(result)):
            await _announce(session, chat, task, recovering=recovering)
        return
    if error:
        await _finish(session, chat, task, "failed", {"summary": error}, recovering=recovering)
        return
    if task.status == "waiting_for_user" and not recovering:
        from agent.v2.tool_permission_gate import waiting_for_permission
        if waiting_for_permission(chat.id):
            return  # The turn ended while detached code was still asking.
    if await _has_work(session, chat.id):
        if await inputs.queued(session, chat.id):
            return
        if not await _transition(session, task, status="waiting_for_children", result=None, pause_id=None):
            return
        # A cancellation can win the write after the first lookup. In that
        # case there is no later completion to wake us. Recheck under the
        # same SQLite write transaction used for the wait transition.
        if await _has_work(session, chat.id):
            await session.commit()
            if not recovering:
                await changed(chat, task)
            return
    if await inputs.queued(session, chat.id):
        await session.commit()
        return
    result = await result_for(session, task)
    if recovering:
        last = await session.scalar(select(ChatItem.item_type).where(
            ChatItem.chat_id == chat.id, ChatItem.id > task.start_item_id, ChatItem.parent_item_id.is_(None)
        ).order_by(ChatItem.id.desc()).limit(1))
    if recovering and (last not in ("assistant_message", "media_display") or
                       not (result["summary"] or result["media_ids"])):
        await _finish(session, chat, task, "failed", {"summary": "Interrupted by restart. Check the child chat before retrying."},
                      recovering=True)
    else:
        await _finish(session, chat, task, "completed", result, recovering=recovering)


async def turn_over(actor, turn):
    if turn.stopped or actor.stopped or actor.ended or actor._restarting or actor._retry is not None:
        return
    error = turn.error or turn.projection.error
    async with actor._queue_lock:
        async with _db().async_session_maker() as session:
            task = await current(session, actor.chat_id)
            if task is not None:
                chat = await session.get(Chat, actor.chat_id)
                if managed(chat):
                    await _settle(session, chat, task, error=error.message if error else None)


async def removed_pause(session, chat_id, pause_id, reason="The pending request was deleted.", *, items=()):
    from agent.v2.tool_permission_gate import pending_card
    from . import chats

    card = next((item for item in items if item.chat_id == chat_id and pending_card(item)), None)
    if pause_id is None and card is None:
        return False
    task = await current(session, chat_id)
    # A live permission in detached code can coexist with a different
    # foreground question. Only a persisted pause is matched by pause_id.
    if not task or (card is None and task.pause_id not in (None, pause_id)):
        return False
    if card and (card.id <= task.start_item_id or card.created_at < task.created_at):
        return False  # A late answer to an older card must not stop a later assignment.
    await chats.actor(chat_id).stop(keep_generating=False, assignment_id=task.id,
                                    cancel_reason=reason, stop_marker=False)
    return True


async def stop_before_clear(session, chat_id):
    from . import chats
    from agent.v2.tool_permission_gate import close_chat_requests

    if await session.scalar(active().where(
            (ChatTask.chat_id == chat_id) | (ChatTask.requester_id == chat_id)).limit(1)):
        await chats.actor(chat_id).stop(keep_generating=False, stop_marker=False)
        close_chat_requests(chat_id)


async def settle_at_startup(session):
    ids = list(await session.scalars(active().with_only_columns(ChatTask.id).order_by(ChatTask.id.desc())))
    for task_id in ids:
        task = await session.get(ChatTask, task_id)
        chat = await session.get(Chat, task.chat_id)
        if managed(chat):
            await _settle(session, chat, task, recovering=True)


_waiters: dict[tuple[str, int], set[asyncio.Event]] = {}


async def wait(chat_id: int, timeout: float):
    """A bounded wait never cancels the actor. Follow child work across idle turns."""
    from core.profile_context import get_current_profile
    from . import chats

    key = (get_current_profile(), chat_id)
    event = asyncio.Event()
    listeners = _waiters.setdefault(key, set())
    listeners.add(event)
    try:
        async with asyncio.timeout(min(30.0, max(0.0, timeout))):
            while True:
                event.clear()
                async with _db().async_session_maker() as session:
                    task = await current(session, chat_id)
                    if task and task.status == "waiting_for_user":
                        return False
                    if not task:
                        if await admission.open_pause(session, chat_id):
                            return False
                        actor = chats.actor(chat_id)
                        if actor.task is None or actor.task.done():
                            owned = list(await session.scalars(active().where(ChatTask.requester_id == chat_id)))
                            if not owned or any(t.status == "waiting_for_user" for t in owned):
                                return False
                # A child can pause on a card while its turn is still running.
                # A root chat without assignments has only the actor's idle signal.
                if not task and actor.task is not None and not actor.task.done():
                    await chats.wait_idle(chat_id)
                else:
                    await event.wait()
    except TimeoutError:
        return True
    finally:
        listeners.discard(event)
        if not listeners:
            _waiters.pop(key, None)


async def cancel(task_id: int, requester_id: int, *, keep_generating=False):
    """Return the result if the assignment already finished, even if its chat has moved on."""
    from . import chats

    async with _db().async_session_maker() as session:
        task = await session.get(ChatTask, task_id)
        if not task or task.requester_id != requester_id or task.deleted_at:
            raise ValueError("No such assignment from this chat.")
        if not task.finished_at:
            await chats.actor(task.chat_id).stop(keep_generating=keep_generating, assignment_id=task_id)
            await session.refresh(task)
        return describe(task)


async def claim_cancel(chat_id: int, task_id: int, reason=None):
    """Under the child's queue lock, before Stop, so a late cancel can't hit a new turn."""
    from agent.v2.timers import end_timers, note_stop

    async with _db().async_session_maker() as session:
        task = await current(session, chat_id)
        if task is None or task.id != task_id:
            return False
        chat = await session.get(Chat, chat_id)
        if not await _finish(session, chat, task, "cancelled", {"summary": reason or "Cancelled."}, wake=bool(reason)):
            return False
        note_stop(chat_id)
        await end_timers(session, chat_id, reason="stopped")
        return True


async def stop_snapshot(chat_id: int, *, claimed=False, keep_generating=False):
    """Close this assignment and capture the exact descendants to stop before releasing the queue."""
    async with _db().async_session_maker() as session:
        owned = list(await session.scalars(active().where(ChatTask.requester_id == chat_id)
                                          .with_only_columns(ChatTask.id)))
        task = await current(session, chat_id)
        if task:
            chat = await session.get(Chat, chat_id)
            await _finish(session, chat, task, "cancelled", {"summary": "Stopped in child chat."})
        if claimed or task:
            from agent.v2 import background, tool_permission_gate

            # Detached code is no longer in the turn's job ledger. Mark it
            # stopped before releasing its card so the receipt cannot wake it.
            if not keep_generating:
                for run in background.list_runs(chat_id, include_finished=False):
                    run.wake = False
                    await run.control.cancel()
            tool_permission_gate.close_chat_requests(chat_id, delegated_only=keep_generating)
        return owned


async def cancel_children(chat_id: int, owned: list[int], *, keep_generating=False):
    # Never hold the requesting actor's lock while entering another actor.
    if owned:
        await asyncio.gather(*(cancel(child, chat_id, keep_generating=keep_generating) for child in owned))


async def stopped(chat_id: int):
    await cancel_children(chat_id, await stop_snapshot(chat_id))


async def forget(session, chat_ids: list[int]):
    """Preserve a child's work as an independent chat when its parent is trashed."""
    if not chat_ids:
        return
    await session.execute(update(Chat).where(
        Chat.parent_chat_id.in_(chat_ids) | (Chat.id.in_(chat_ids) & Chat.parent_chat_id.is_not(None))
    ).values(parent_chat_id=None))
    await session.execute(update(ChatTask).where(
        ChatTask.chat_id.in_(chat_ids) | ChatTask.requester_id.in_(chat_ids)
    ).values(deleted_at=datetime.utcnow()))


async def detach_for_move(session, chat_id):
    """A move never silently extends an ongoing assignment to a second project."""
    from fastapi import HTTPException
    from sqlalchemy import or_

    live = await session.scalar(active().join(Chat, Chat.id == ChatTask.chat_id).where(or_(
        ChatTask.chat_id == chat_id, ChatTask.requester_id == chat_id, Chat.parent_chat_id == chat_id
    )).limit(1))
    if live:
        raise HTTPException(status_code=409, detail="Finish or stop delegated work before moving the chat.")
    await forget(session, [chat_id])
