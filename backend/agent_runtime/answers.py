"""Answers to a runtime chat's pause: a question answered, a permission approved or declined.

Recording an answer is one transaction: the card's response item, the pause's
new state, and the input that starts the next turn. An approval also creates
the execution receipt (a ``runtime_jobs`` row bound to the exact arguments)
in that transaction, so a crash after the claim can't run the call twice:
the actor runs the call its receipt names, once, and the result goes to the
model as the next turn's input.

A delegated task that needs permission for a step inside it pauses the same
way: its saved continuation becomes a job row, and approving resumes the task
from that step (it isn't started over), its result answering the original
call. Pauses saved by an earlier version of Stimma are answered the same way.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select

from core.logging import get_logger

from . import inputs
from .ledger import Ledger, Receipt, ledger

log = get_logger(__name__)

# An approved call's result, when the conversation already shows it as the call's result.
RESULT_ABOVE = "Its result is the call's result above."


async def record(session, ws_manager, chat, pause, request_item_id: Optional[int], response: dict, *,
                 response_saved: bool = False, carry: Optional[dict] = None) -> bool:
    """Record the answer to ``pause``. Returns True when the next turn should start.

    ``response_saved``: the card's response item is already written.
    ``carry``: more for the approved call's input (the reply's provider state,
    calls from the same reply that never ran).
    """
    from agent.v2.permissions import apply_permission, apply_stp_permission
    from database import ChatItem

    args = json.loads(pause.args_json or "{}")
    data = dict(response)
    if request_item_id is not None:
        data["request_item_id"] = request_item_id
    item = None
    if not response_saved:
        item = ChatItem(chat_id=chat.id, item_type="hitl_response", item_metadata=json.dumps(data))
        session.add(item)
        await session.flush()  # its id: a Stop before the approved call starts marks this card
    pause.answer = json.dumps(response)
    starts_turn = True
    replaced = None
    if pause.kind == "ask_user":
        answer = response.get("answer")
        if answer is None and response.get("selected_media_ids"):
            answer = f"(selected media {response['selected_media_ids']})"
        pause.state = "resolved"
        pause.resolved_at = datetime.utcnow()
        result_text = f"The user answered: {answer or ''}"
        call_id = select(func.max(ChatItem.id)).where(
            ChatItem.chat_id == chat.id, ChatItem.item_type == "tool_call",
            ChatItem.tool_call_id == pause.tool_use_id).scalar_subquery()
        replaced = (await session.execute(select(ChatItem).where(
            ChatItem.chat_id == chat.id, ChatItem.item_type == "tool_result",
            ChatItem.tool_call_id == pause.tool_use_id, ChatItem.id > call_id).limit(1))).scalar_one_or_none()
        if replaced is not None:
            # Earlier versions marked an open question as failed when its chat was reopened.
            replaced.tool_result = result_text
        else:
            session.add(ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id=pause.tool_use_id,
                                 tool_result=result_text))
        text = f"The user answered your question ({args.get('question', '')!s:.200}): {answer or ''}"
        session.add(inputs.new(chat.id, "answer", f"answer-{pause.id}", {"text": text, "pause_id": pause.id}))
    else:
        approved = bool(response.get("approved"))
        scope = response.get("scope") or "once"
        if pause.tool_name == "call_tool" and args.get("tool_id"):
            await apply_stp_permission(args["tool_id"], scope, approved, chat)
        else:
            await apply_permission(pause.tool_name, scope, approved, chat)
        if approved:
            pause.state = "claimed"
            pause.claimed_at = datetime.utcnow()
            job = await _continuation(session, chat.id, pause) if pause.kind == "delegate" else None
            if job is not None:
                job.state = "admitted"  # the task resumes from its saved state
            else:
                job = Ledger.new_row(chat.id, 0, f"{pause.tool_use_id}:approved", pause.tool_name, args,
                                     state="admitted")
                session.add(job)
            await session.flush()
            pause.job_id = job.id
            card = {"response_item_id": item.id} if item is not None else {}
            session.add(inputs.new(chat.id, "answer", f"answer-{pause.id}",
                                   {"pause_id": pause.id, "job_id": job.id, "approved": True, **card,
                                    **(carry or {})}))
        else:
            # Declining ends the run, as it always has.
            pause.state = "resolved"
            pause.resolved_at = datetime.utcnow()
            starts_turn = False
    await session.commit()
    if item is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": item.to_dict()})
    if replaced is not None:
        await ws_manager.broadcast("chat_item_updated", {"chat_id": chat.id, "item": replaced.to_dict()})
    return starts_turn


async def run_approved(grant, input_row, *, in_history: bool = False) -> str:
    """Carry out what an approval claimed, once. Returns the next turn's text.

    ``in_history``: the session rebuilds its conversation from the chat's
    items (Stimma's own loop), so the call's result item is already in it as
    the call's result; the text then points there instead of repeating it.
    A vendor's session keeps its own transcript and gets the result here.

    The approved call runs with exactly its arguments; an approved step inside
    a delegated task resumes that task. Either way only a job still
    ``admitted`` with no kill decision starts, checked under the admission
    lock against a fresh read: a Stop settles an approval that hasn't started
    as not run, and nothing (a later turn reopening admission included)
    starts it after that. The result counts as delivered only once the harness
    takes in the turn that carries it (the actor marks it then).
    """
    data = inputs.payload(input_row)
    if await _is_continuation(grant, data):
        return await _resume_delegate(grant, data, in_history=in_history)
    text = await _run_approved_call(grant, input_row, in_history=in_history)
    if data.get("provider_state"):
        await _stamp_call(grant, data)
    if data.get("not_run"):
        text += ("\nNot run, from the same reply: " + "; ".join(data["not_run"]) +
                 ". Issue them again if they're still needed.")
    return text


async def _run_approved_call(grant, input_row, *, in_history: bool = False) -> str:
    """Run the call an approval claimed (exactly its arguments, once)."""
    from database import ChatItem, RuntimeJob, RuntimePause
    from database_registry import get_database_registry

    from . import admission
    from .dispatch import _await_job, _work
    from .tool_calls import tool_scope

    data = inputs.payload(input_row)
    db = get_database_registry().get_database(grant.profile_id)
    async with db.async_session_maker() as session:
        job = await session.get(RuntimeJob, data.get("job_id"))
        pause = await session.get(RuntimePause, data.get("pause_id"))
        if job is None or pause is None:
            return ""
        run = None
        from database import Chat
        from .tool_calls import execution_workspace_dir
        gate = admission.gate(grant.chat_key)
        # Admitted like any call: under the admission lock, against the Stop fence.
        async with gate.lock:
            await session.refresh(job)
            receipt = Receipt.from_json(job.receipt)
            unstarted = receipt is None and job.state == "admitted"
            if unstarted and (job.decision == "kill" or (gate.fenced and gate.reason == "stop")):
                receipt = Receipt.text(admission.STOPPED_TEXT, is_error=True)
                await ledger.write_receipt(session, job.id, receipt, "cancelled")
                await session.commit()
            elif unstarted:
                chat = await session.get(Chat, grant.chat_id)
                job.state = "running"
                call_item = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name=job.tool_name,
                                     tool_call_id=pause.tool_use_id, tool_args=job.args_json,
                                     item_metadata=json.dumps({"runtime_job": job.id}))
                session.add(call_item)
                await session.commit()
                from utils.websocket import ws_manager
                await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": call_item.to_dict()})
                run = ledger.start(job.id, grant.chat_key, job.tool_name, _work(
                    grant, job.id, pause.tool_use_id, job.tool_name, job.args_json, call_item.id,
                    str(execution_workspace_dir(chat)), tool_scope(chat), None))
        if run is not None:
            receipt = await _await_job(run, None)
        elif receipt is None:
            receipt = Receipt.text("The approved call was interrupted before it finished; check its effects "
                                   "before issuing it again.", is_error=True)
        await session.refresh(job)
        pause.state = "resolved"
        pause.resolved_at = datetime.utcnow()
        await session.commit()
    if job.state == "cancelled" and run is None:
        if receipt.summary() == admission.STOPPED_TEXT:
            return (f"The user approved {job.tool_name}, then stopped before it started, so it did not run. "
                    "Ask before issuing it again.")
        return (f"The user approved {job.tool_name}, then stopped it before it finished. Check its effects "
                "before issuing it again.")
    if in_history:
        return f"The user approved {job.tool_name}, and it ran exactly as you issued it. {RESULT_ABOVE}"
    return (f"The user approved {job.tool_name}, and it ran exactly as you issued it. Its result:\n"
            f"{receipt.summary(4000)}")


async def mark_not_run(session, chat_id: int, job_ids: list[int]) -> list:
    """Stop settled these approved calls before they started: their cards say so. Returns the items to send.

    In the Stop's transaction (the caller commits): each approval's pause is
    resolved and its response item gains ``stopped``, which the card shows.
    """
    from sqlalchemy import select

    from database import ChatItem, RuntimeInput, RuntimePause

    if not job_ids:
        return []
    changed = []
    pauses = (await session.execute(select(RuntimePause).where(
        RuntimePause.chat_id == chat_id, RuntimePause.job_id.in_(job_ids)))).scalars().all()
    for pause in pauses:
        pause.state = "resolved"
        pause.resolved_at = datetime.utcnow()
        answer = (await session.execute(select(RuntimeInput).where(
            RuntimeInput.chat_id == chat_id, RuntimeInput.input_uid == f"answer-{pause.id}"))).scalar_one_or_none()
        item_id = inputs.payload(answer).get("response_item_id") if answer is not None else None
        item = await session.get(ChatItem, item_id) if item_id else None
        if item is None:
            continue
        try:
            meta = json.loads(item.item_metadata or "{}")
        except (TypeError, ValueError):
            meta = {}
        meta["stopped"] = True
        item.item_metadata = json.dumps(meta)
        changed.append(item)
    return changed


# -- a delegated task paused inside --------------------------------------------------------

DELEGATE_PAUSED_TEXT = ("A step inside this delegated task needs the user's permission, and the request is shown "
                        "to them. Stop here and end your turn; if they approve, the task carries on from that step "
                        "and its result arrives as the next message.")


def _saved_pause(chat) -> Optional[dict]:
    """Take the resume point an unwound turn saved on the chat (a delegated task's, or an earlier version's)."""
    try:
        settings = json.loads(chat.generation_settings or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(settings, dict):
        return None
    pending = settings.pop("_v2_pending", None)
    chat.generation_settings = json.dumps(settings)
    return pending if isinstance(pending, dict) and pending.get("tool_call_id") else None


def pause_from_saved(session, chat, pending: dict, *, generation: int):
    """A runtime pause for a saved resume point: its call, and (for a delegated task) its continuation.

    Added to the caller's transaction. Returns the pause.
    """
    from database import RuntimePause

    from .ledger import args_hash
    from .tool_calls import parse_tool_args

    name = pending.get("tool_name") or ""
    args = parse_tool_args(pending.get("fn_arguments"))
    delegate = pending.get("delegate_state")
    pause = RuntimePause(chat_id=chat.id, kind="delegate" if delegate else "permission",
                         tool_use_id=pending["tool_call_id"], tool_name=name,
                         args_json=json.dumps(args, default=str), args_hash=args_hash(name, args), state="open")
    session.add(pause)
    if delegate:
        job = Ledger.new_row(chat.id, generation, f"{pending['tool_call_id']}:approved", "delegate",
                             {"continuation": pending}, state="paused")
        session.add(job)
    return pause


async def delegate_paused(job_id: int, chat_key: tuple[str, int]) -> Receipt:
    """A delegate call stopped for a permission inside its task: the chat pauses like any other card.

    The task saved where it stopped; that becomes the pause's continuation.
    The call's receipt says the user was asked.
    """
    from core.profile_context import ProfileScope
    from database import Chat, RuntimeJob
    from database_registry import get_database_registry

    from . import admission
    from .dispatch import _notify_pause

    profile_id, chat_id = chat_key
    gate = admission.gate(chat_key)
    with ProfileScope(profile_id):
        db = get_database_registry().get_database(profile_id)
        async with gate.lock, db.async_session_maker() as session:
            job = await session.get(RuntimeJob, job_id)
            chat = await session.get(Chat, chat_id)
            pending = _saved_pause(chat) if chat is not None else None
            if job is None or pending is None or not pending.get("delegate_state"):
                receipt = Receipt.text("Error: The task stopped to wait for the user, and couldn't be paused.",
                                       is_error=True)
                if job is not None:
                    await ledger.write_receipt(session, job_id, receipt, "failed")
                await session.commit()
                return receipt
            pause_from_saved(session, chat, pending, generation=job.generation)
            receipt = Receipt.text(DELEGATE_PAUSED_TEXT)
            await ledger.write_receipt(session, job_id, receipt, "paused")
            # Other calls still running finish in the background and report back.
            await ledger.set_decision(session, chat_id, "detach")
            await session.commit()
            admission.fence(chat_key, "pause")
            gate.paused.add(job.tool_use_id)
    _notify_pause(chat_key, job.tool_use_id)
    return receipt


async def _continuation(session, chat_id: int, pause):
    from sqlalchemy import select

    from database import RuntimeJob

    return (await session.execute(select(RuntimeJob).where(
        RuntimeJob.chat_id == chat_id, RuntimeJob.tool_use_id == f"{pause.tool_use_id}:approved",
        RuntimeJob.state == "paused", RuntimeJob.deleted_at.is_(None)).order_by(RuntimeJob.id.desc()).limit(1)
    )).scalar_one_or_none()


async def _is_continuation(grant, data: dict) -> bool:
    from database import RuntimeJob
    from database_registry import get_database_registry

    if not data.get("job_id"):
        return False
    db = get_database_registry().get_database(grant.profile_id)
    async with db.async_session_maker() as session:
        job = await session.get(RuntimeJob, data["job_id"])
        if job is None or job.tool_name != "delegate":
            return False
        try:
            return "continuation" in json.loads(job.args_json or "{}")
        except (TypeError, ValueError):
            return False


async def _resume_delegate(grant, data: dict, *, in_history: bool = False) -> str:
    """Resume a delegated task from the step the user approved, once; its result answers the delegate call."""
    from database import RuntimeJob, RuntimePause
    from database_registry import get_database_registry

    from . import admission
    from .dispatch import _await_job

    db = get_database_registry().get_database(grant.profile_id)
    async with db.async_session_maker() as session:
        job = await session.get(RuntimeJob, data.get("job_id"))
        pause = await session.get(RuntimePause, data.get("pause_id"))
        if job is None or pause is None:
            return ""
        step = pause.tool_name
        run = None
        gate = admission.gate(grant.chat_key)
        # Admitted like any call: under the admission lock, against the Stop fence.
        async with gate.lock:
            await session.refresh(job)
            receipt = Receipt.from_json(job.receipt)
            unstarted = receipt is None and job.state == "admitted"
            if unstarted and (job.decision == "kill" or (gate.fenced and gate.reason == "stop")):
                receipt = Receipt.text(admission.STOPPED_TEXT, is_error=True)
                await ledger.write_receipt(session, job.id, receipt, "cancelled")
                await session.commit()
            elif unstarted:
                job.state = "running"
                await session.commit()
                continuation = json.loads(job.args_json or "{}").get("continuation") or {}
                run = ledger.start(job.id, grant.chat_key, "delegate", _delegate_work(grant, job.id, continuation))
        if run is not None:
            receipt = await _await_job(run, None)
        elif receipt is None:
            receipt = Receipt.text("The delegated task was interrupted before it finished; check its effects "
                                   "before starting it again.", is_error=True)
        await session.refresh(job)
        await session.refresh(pause)
        if pause.state == "claimed":
            pause.state = "resolved"
            pause.resolved_at = datetime.utcnow()
        await session.commit()
    if job.state == "cancelled" and run is None:
        if receipt.summary() == admission.STOPPED_TEXT:
            return (f"The user approved {step} inside the delegated task, then stopped before the task carried on, "
                    "so it did not resume. Ask before starting it again.")
        return (f"The user approved {step} inside the delegated task, then stopped it before it finished. Check "
                "its effects before starting it again.")
    if in_history:
        return (f"The user approved {step} inside the delegated task, and the task carried on from there. "
                f"{RESULT_ABOVE}")
    return (f"The user approved {step} inside the delegated task, and the task carried on from there. "
            f"Its result:\n{receipt.summary(4000)}")


def _delegate_work(grant, job_id: int, continuation: dict):
    async def work() -> Receipt:
        from agent.hitl import HumanActionRequired
        from agent.v2.tools.delegate import _run_delegate_loop
        from agent.v2.workspace import get_project_workspace
        from core.profile_context import ProfileScope
        from database import Chat, ChatItem
        from database_registry import get_database_registry

        from . import admission
        from .dispatch import _ws
        from .routing import chat_route
        from .tool_calls import execution_workspace_dir

        state = continuation.get("delegate_state") or {}
        gate = admission.gate(grant.chat_key)
        db = get_database_registry().get_database(grant.profile_id)
        with ProfileScope(grant.profile_id):
            async with db.async_session_maker() as session:
                chat = await session.get(Chat, grant.chat_id)
                route = await chat_route(session, chat)
                project_dir = get_project_workspace(chat.project_id) if chat.project_id else None
                try:
                    result, _usage = await _run_delegate_loop(
                        task=state.get("task", ""), context=state.get("context"), specialist=state.get("specialist"),
                        max_turns=state.get("max_turns", 20), session=session, chat_id=chat.id,
                        workspace_dir=str(execution_workspace_dir(chat)),
                        project_workspace_dir=str(project_dir) if project_dir else None,
                        interrupt_checker=lambda: gate.fenced and gate.reason == "stop",
                        parent_item_id=state.get("parent_item_id"), ws_manager=_ws(), chat=chat,
                        parent_turn=state.get("parent_turn", 0), parent_remaining=state.get("parent_remaining", []),
                        effective_model_slug=route.model_slug if route else None,
                        resume_messages=state.get("messages"), resume_from_turn=state.get("delegate_turn", 0),
                        resume_pending_tool={"id": continuation["tool_call_id"], "type": "function", "function": {
                            "name": continuation.get("tool_name"), "arguments": continuation.get("fn_arguments")}},
                        resume_remaining_tools=state.get("remaining_tools", []),
                        resume_created_media_ids=state.get("created_media_ids", []),
                        resume_invoked_skills=state.get("invoked_skills"),
                    )
                except HumanActionRequired:
                    # Another step needs permission: the chat pauses again, from that step.
                    return await delegate_paused(job_id, grant.chat_key)
                except asyncio.CancelledError:
                    async with db.async_session_maker() as fresh:
                        await ledger.write_receipt(fresh, job_id, Receipt.text("Error: Stopped before it finished.",
                                                                               is_error=True), "cancelled")
                        await fresh.commit()
                    raise
                result = result if isinstance(result, str) else str(result)
                parent = await session.get(ChatItem, state.get("parent_item_id")) if state.get("parent_item_id") else None
                item = ChatItem(chat_id=chat.id, item_type="tool_result",
                                tool_call_id=(parent.tool_call_id if parent is not None and parent.tool_call_id
                                              else f"delegate_{state.get('parent_item_id')}"),
                                tool_result=result)
                session.add(item)
                receipt = Receipt.text(result, is_error=result.startswith("Error"))
                await ledger.write_receipt(session, job_id, receipt, "done")
                await session.commit()
                await _ws().broadcast("chat_item_created", {"chat_id": chat.id, "item": item.to_dict()})
                return receipt

    return work


async def _stamp_call(grant, data: dict) -> None:
    """The reply's provider state on the approved call's item, so later turns replay the reply whole."""
    from sqlalchemy import select

    from database import ChatItem, RuntimePause
    from database_registry import get_database_registry

    db = get_database_registry().get_database(grant.profile_id)
    async with db.async_session_maker() as session:
        pause = await session.get(RuntimePause, data.get("pause_id"))
        if pause is None:
            return
        item = (await session.execute(select(ChatItem).where(
            ChatItem.chat_id == grant.chat_id, ChatItem.item_type == "tool_call",
            ChatItem.tool_call_id == pause.tool_use_id).order_by(ChatItem.id.desc()).limit(1))).scalar_one_or_none()
        if item is None:
            return
        try:
            metadata = json.loads(item.item_metadata or "{}")
        except (TypeError, ValueError):
            metadata = {}
        metadata["llm_provider_state"] = data["provider_state"]
        item.item_metadata = json.dumps(metadata)
        await session.commit()


async def answer_saved_pause(session, ws_manager, chat, response: dict) -> Optional[bool]:
    """Answer a permission card an earlier version of Stimma saved (its turn unwound, its resume point on the chat).

    The approved call runs exactly as issued (a delegated task resumes from
    its step) through the chat's actor; calls after it in the same reply are
    listed for the model. Returns whether a turn starts, or None when there
    was no saved card to answer.
    """
    pending = _saved_pause(chat)
    if pending is None:
        await session.commit()
        return None
    pause = pause_from_saved(session, chat, pending, generation=0)
    await session.flush()
    carry = {}
    if pending.get("llm_provider_state") and not pending.get("delegate_state"):
        carry["provider_state"] = pending["llm_provider_state"]
    not_run = [f"{c.get('fn_name')}({str(c.get('fn_arguments') or '')[:120]})"
               for c in pending.get("remaining_tool_calls") or [] if isinstance(c, dict) and c.get("fn_name")]
    if not_run and not pending.get("delegate_state"):
        carry["not_run"] = not_run
    return await record(session, ws_manager, chat, pause, response.get("request_item_id"), response,
                        response_saved=True, carry=carry)
