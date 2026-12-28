"""Agent tools for persistent Stimma conversations. The current chat is always supplied by dispatch."""
from __future__ import annotations

import json
import uuid

from sqlalchemy import func, select

from agent_runtime import admission, chat_access as access, chat_tasks as tasks, chats, inputs
from database import Chat, ChatItem, ChatTask
from utils.websocket import ws_manager

from ..tools_registry import ToolParameter as Param, tool

TARGET = Param("target_chat_id", "integer", "Chat ID from chat_list, a child_chat_id or the user's @chat:<id>.")
TASK = Param("task_id", "integer", "Assignment ID from delegate_task or chat_send.")
WAIT = Param("timeout", "number", "Seconds to wait, at most 30. Timeout leaves the work running.", required=False)
REFS = [
    Param("media_ids", "array", "Media to attach in the other workspace.", required=False, items={"type": "integer"}),
    Param("asset_ids", "array", "Assets to attach at their current revisions.", required=False, items={"type": "integer"}),
]
LAUNCH = [
    Param("task", "string", "Self-contained brief. Include the desired outputs and constraints."),
    Param("title", "string", "Short name for the chat.", required=False),
    Param("model", "string", "Exact model from agent_capabilities. Defaults to yours.", required=False),
    Param("effort", "string", "Reasoning level supported by the chosen model.", required=False),
    *REFS,
]


def _json(result):
    return json.dumps(result, ensure_ascii=False)


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Provide a nonempty message or task.")
    return value.strip()


@tool("agent_capabilities", "Available agent models, providers and supported reasoning levels. "
      "Use the exact model ID when delegating to a requested model.", [
          Param("search", "string", "Filter by name, provider or model ID.", required=False)])
async def capabilities(*, session, chat_id, search="", **kwargs):
    caller = await access.source(session, chat_id)
    models = await access.catalog(caller)
    return _json({"chat_id": chat_id, "models": [m for m in models if search.casefold() in
                                               " ".join((m["name"], m["model"], m["provider"])).casefold()]})


def _metadata(caller, mids):
    meta = {"agent_from": caller.id}
    if mids:
        meta["attachments"] = [{"media_id": mid} for mid in mids]
    return meta


async def _launch(session, caller, task, title, model, effort, media_ids, asset_ids, *, delegated):
    task = _text(task)
    slug, level = await access.choose(session, caller, model, effort)
    mids = await access.references(session, media_ids, asset_ids)
    if admission.gate(chats.actor(caller.id).key).fenced:
        raise ValueError("The requesting chat has stopped or paused.")
    child = Chat(name=(title or task.splitlines()[0]).strip()[:80], project_id=caller.project_id,
                 parent_chat_id=caller.id if delegated else None, model_slug=slug, reasoning_effort=level,
                 agent_tool_config=caller.agent_tool_config, additional_instructions=caller.additional_instructions)
    session.add(child)
    await session.flush()
    item = ChatItem(chat_id=child.id, item_type="user_message", message_text=task,
                    item_metadata=_json(_metadata(caller, mids)), media_ids=_json(mids) if mids else None)
    session.add(item)
    await session.flush()
    await chats.attach_media(session, child, item, mids)
    assignment = await tasks.begin(session, child, item, requested_model=model)
    session.add(inputs.new(child.id, "user", f"agent-{item.id}", {}, source_item_id=item.id))
    await session.commit()
    chats.signal(child.id)
    await ws_manager.broadcast("chat_created", {"chat": child.to_dict()})
    await tasks.changed(child, assignment)
    return child, assignment


@tool("delegate_task", "Start a persistent child in parallel with a fresh brief, separate workspace and shared project. "
      "Results, media IDs and questions wake you automatically, even after you end this turn. "
      "Use chat_send on the child for revisions. Use show(role='final') for selected media in your chat.",
      [*LAUNCH, Param("mode", "string", "Default async. wait is bounded.", required=False, enum=["async", "wait"]), WAIT])
async def delegate_task(task, *, session, chat_id, title=None, model=None, effort=None, media_ids=None,
                        asset_ids=None, mode="async", timeout=20, **kwargs):
    caller = await access.source(session, chat_id)
    if mode not in ("async", "wait"):
        raise ValueError("Choose async or wait.")
    child, assignment = await _launch(session, caller, task, title, model, effort, media_ids, asset_ids, delegated=True)
    if mode == "wait":
        await tasks.wait(child.id, timeout)
        await session.refresh(assignment)
        await tasks.acknowledge(session, assignment, caller.id)
    return _json(tasks.describe(assignment))


@tool("chat_launch", "Start an independent top-level chat in this project. No completion notification. "
      "Use delegate_task when you need the result.", LAUNCH)
async def launch(task, *, session, chat_id, title=None, model=None, effort=None, media_ids=None, asset_ids=None, **kwargs):
    caller = await access.source(session, chat_id)
    chat, _ = await _launch(session, caller, task, title, model, effort, media_ids, asset_ids, delegated=False)
    return _json(access.brief(chat))


@tool("task_status", "Read an assignment you requested. Reading the result acknowledges delivery. "
      "No polling needed, completion wakes you.", [TASK])
async def status(task_id, *, session, chat_id, **kwargs):
    await access.source(session, chat_id)
    task = await session.get(ChatTask, task_id)
    if not task or task.requester_id != chat_id or task.deleted_at:
        raise ValueError("No such assignment from this chat.")
    await tasks.acknowledge(session, task, chat_id)
    return _json(tasks.describe(task))


@tool("task_cancel", "Stop an assignment you requested and its descendants. Preserve the child chat.", [TASK])
async def cancel(task_id, *, session, chat_id, **kwargs):
    await access.source(session, chat_id)
    return _json(await tasks.cancel(task_id, chat_id))


@tool("chat_list", "Discover chats in this project, including children. Outside a project, lists unfiled chats.", [
    Param("search", "string", "Filter chat names.", required=False),
    Param("before_id", "integer", "Page before this chat ID.", required=False)])
async def list_chats(*, session, chat_id, search=None, before_id=None, **kwargs):
    caller = await access.source(session, chat_id)
    query = select(Chat).where(Chat.project_id == caller.project_id, Chat.deleted_at.is_(None),
                               Chat.scope_kind.is_(None), Chat.flow_id.is_(None), Chat.id != caller.id)
    if before_id:
        query = query.where(Chat.id < before_id)
    if search:
        query = query.where(Chat.name.icontains(search, autoescape=True))
    rows = list(await session.scalars(query.order_by(Chat.id.desc()).limit(51)))
    return _json({"chat_id": chat_id, "parent_chat_id": caller.parent_chat_id,
                  "chats": [access.brief(c) for c in rows[:50] if tasks.managed(c)],
                  "before_id": rows[49].id if len(rows) > 50 else None})


@tool("chat_read", "Read a chat's most recent messages or activity in chronological order. "
      "Use after_id for updates, before_id for older items.", [
          TARGET, Param("view", "string", "Default messages.", required=False, enum=["messages", "activity"]),
          Param("before_id", "integer", "Older than this item.", required=False),
          Param("after_id", "integer", "Newer than this item. Use 0 to start at the beginning.", required=False),
          Param("item_id", "integer", "Return just this item, e.g. to continue its text.", required=False),
          Param("text_offset", "integer", "Start at the item's next_text_offset.", required=False),
          Param("limit", "integer", "Number of items (default 20, max 50).", required=False)])
async def read(target_chat_id, *, session, chat_id, view="messages", before_id=None, after_id=None,
               item_id=None, text_offset=0, limit=20, **kwargs):
    caller = await access.source(session, chat_id)
    dest = await access.target(session, caller, target_chat_id)
    return _json(await access.read(session, caller, dest, before=before_id, after=after_id, limit=limit, view=view,
                                   item_id=item_id, text_offset=text_offset))


async def _answer(session, caller, dest, answer_to, message):
    from routes.chats import _hitl_answer_lock

    async with _hitl_answer_lock(dest.id):
        task = await tasks.current(session, dest.id)
        pause = await admission.open_pause(session, dest.id)
        if (not task or task.requester_id != caller.id or not pause or pause.kind != "ask_user"
                or pause.id != answer_to or task.pause_id != answer_to):
            raise ValueError("No matching open question on your assignment. Only the user can grant permission.")
        card = await session.scalar(select(ChatItem.id).where(
            ChatItem.chat_id == dest.id, ChatItem.item_type == "hitl_request",
            func.json_extract(ChatItem.item_metadata, "$.tool_call_id") == pause.tool_use_id
        ).order_by(ChatItem.id.desc()).limit(1))
        if card is None:
            raise ValueError("The question is no longer available.")
        await tasks.acknowledge(session, task, caller.id)
        await chats.answer(session, ws_manager, dest, pause, card, {"answer": message, "agent_from": caller.id})
        return {"chat_id": dest.id, "task_id": task.id, "delivery": "answered"}


async def _send(session, caller, dest, message, mode, mids):
    if mode not in ("auto", "queue", "steer", "restart"):
        raise ValueError("Choose auto, queue, steer or restart.")
    if await admission.open_pause(session, dest.id):
        raise ValueError("Waiting for an answer. Use answer_to for a child question. Only the user can grant permission.")
    payload = {"message_text": _text(message), "item_metadata": _metadata(caller, mids),
               "selected_media_ids": mids}
    actor = chats.actor(dest.id)
    if mode == "restart":
        await actor.restart(payload=payload, requester_id=caller.id)
        delivery = "restarted"
    else:
        # 'steer' starts an idle chat and falls back to queued delivery if its driver is busy.
        how = "queue" if mode == "queue" and actor.running else "steer"
        sent = await actor.enqueue(payload, mode=how, input_uid=f"agent-{uuid.uuid4().hex}", requester_id=caller.id)
        delivery = sent["status"]
    result = {"chat_id": dest.id, "delivery": delivery}
    if dest.parent_chat_id:
        task = await session.scalar(select(ChatTask).where(
            ChatTask.chat_id == dest.id, ChatTask.deleted_at.is_(None)).order_by(ChatTask.id.desc()).limit(1))
        if task and task.requester_id == caller.id:
            result.update(task_id=task.id, next="The result will wake you.")
    return result


@tool("chat_send", "Message a chat. Auto starts an idle chat or steers a running one. Queue sends the next turn. "
      "Restart interrupts first. Messaging a finished child starts a new assignment with its history.", [
          TARGET, Param("message", "string", "Message or revision brief."),
          Param("mode", "string", "Delivery mode.", required=False, enum=["auto", "steer", "queue", "restart"]),
          Param("answer_to", "integer", "Answer a specific child question if you know the answer.", required=False),
          *REFS])
async def send(target_chat_id, message, *, session, chat_id, mode="auto", answer_to=None, media_ids=None,
               asset_ids=None, **kwargs):
    caller = await access.source(session, chat_id)
    dest = await access.target(session, caller, target_chat_id, send=True)
    if answer_to is not None:
        return _json(await _answer(session, caller, dest, answer_to, _text(message)))
    mids = await access.references(session, media_ids, asset_ids)
    return _json(await _send(session, caller, dest, message, mode, mids))


@tool("chat_wait", "Wait briefly for a chat to go idle or need input. Returns latest messages. "
      "For delegated work prefer the automatic completion notification.", [TARGET, WAIT])
async def wait(target_chat_id, *, session, chat_id, timeout=20, **kwargs):
    caller = await access.source(session, chat_id)
    dest = await access.target(session, caller, target_chat_id)
    timed_out = await tasks.wait(dest.id, timeout)
    await session.refresh(dest)
    dest = await access.target(session, caller, dest.id)
    return _json({"timed_out": timed_out, **await access.read(session, caller, dest, limit=3)})


@tool("chat_transfer", "Fork this conversation into a new idle chat, or send a context handoff back to its "
      "source or parent. Forking is explicit. Delegation normally starts with a fresh brief.", [
          Param("action", "string", "Context operation.", enum=["fork", "merge_back"]),
          Param("from_item_id", "integer", "Last item to include in the fork.", required=False),
          Param("message", "string", "Optional handoff note.", required=False)])
async def transfer(action, *, session, chat_id, from_item_id=None, message=None, **kwargs):
    caller = await access.source(session, chat_id)
    if action == "fork":
        from routes.chats import branch_chat
        # Leave the in-flight transfer call itself out of the fork.
        anchor = from_item_id or await session.scalar(select(ChatItem.id).where(
            ChatItem.chat_id == chat_id, ChatItem.item_type.in_(("assistant_message", "user_message", "media_display"))
        ).order_by(ChatItem.id.desc()).limit(1))
        branch = await branch_chat(chat_id, from_chatitem_id=anchor, session=session)
        return _json({"chat_id": branch.id, "name": branch.name, "running": False})
    if action != "merge_back":
        raise ValueError("Choose fork or merge_back.")
    source_id = caller.parent_chat_id
    if caller.original_chatitem_id:
        source_id = await session.scalar(select(ChatItem.chat_id).where(ChatItem.id == caller.original_chatitem_id))
    if not source_id:
        raise ValueError("This chat has no source to merge back into.")
    dest = await access.target(session, caller, source_id, send=True)
    if dest.project_id != caller.project_id:
        raise ValueError("A context transfer stays within one project.")
    from agent_runtime import seeding
    history = await seeding.history(session, chat_id)
    # Items copied by a fork have no inputs of their own. Send only the new work.
    if caller.original_chatitem_id:
        from database import RuntimeInput
        first = await session.scalar(select(RuntimeInput.source_item_id).where(
            RuntimeInput.chat_id == chat_id, RuntimeInput.source_item_id.is_not(None)
        ).order_by(RuntimeInput.id).limit(1))
        history = [item for item in history if first and item.id >= first]
    context = seeding.seed_text(history)
    return _json(await _send(session, caller, dest, f"{message or 'Context handoff'}\n{context}", "queue", []))
