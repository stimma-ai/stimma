"""Answers to a runtime chat's pause: a question answered, a permission approved or declined.

Recording an answer is one transaction: the card's response item, the pause's
new state, and the input that starts the next turn. An approval also creates
the execution receipt (a ``runtime_jobs`` row bound to the exact arguments)
in that transaction, so a crash after the claim can't run the call twice:
the actor runs the call its receipt names, once, and the result goes to the
model as the next turn's input.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from core.logging import get_logger

from . import inputs
from .ledger import Ledger, Receipt, ledger

log = get_logger(__name__)


async def record(session, ws_manager, chat, pause, request_item_id: Optional[int], response: dict) -> bool:
    """Record the answer to ``pause``. Returns True when the next turn should start."""
    from agent.v2.permissions import apply_permission, apply_stp_permission
    from database import ChatItem

    args = json.loads(pause.args_json or "{}")
    data = dict(response)
    if request_item_id is not None:
        data["request_item_id"] = request_item_id
    item = ChatItem(chat_id=chat.id, item_type="hitl_response", item_metadata=json.dumps(data))
    session.add(item)
    await session.flush()  # its id: a Stop before the approved call starts marks this card
    pause.answer = json.dumps(response)
    starts_turn = True
    if pause.kind == "ask_user":
        answer = response.get("answer")
        if answer is None and response.get("selected_media_ids"):
            answer = f"(selected media {response['selected_media_ids']})"
        pause.state = "resolved"
        pause.resolved_at = datetime.utcnow()
        tool_result = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id=pause.tool_use_id,
                               tool_result=f"The user answered: {answer or ''}")
        session.add(tool_result)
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
            job = Ledger.new_row(chat.id, 0, f"{pause.tool_use_id}:approved", pause.tool_name, args, state="admitted")
            session.add(job)
            await session.flush()
            pause.job_id = job.id
            session.add(inputs.new(chat.id, "answer", f"answer-{pause.id}",
                                   {"pause_id": pause.id, "job_id": job.id, "approved": True,
                                    "response_item_id": item.id}))
        else:
            # Declining ends the run, as it always has.
            pause.state = "resolved"
            pause.resolved_at = datetime.utcnow()
            starts_turn = False
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": item.to_dict()})
    return starts_turn


async def run_approved(grant, input_row) -> str:
    """Run the call an approval claimed (exactly its arguments, once). Returns the next turn's text.

    Only a job still ``admitted`` with no kill decision runs, checked under
    the admission lock against a fresh read: a Stop settles an approved call
    that hasn't started as not run, and nothing (a later turn reopening
    admission included) starts it after that. The result counts as delivered
    only once the harness takes in the turn that carries it (the actor marks
    it then).
    """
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
