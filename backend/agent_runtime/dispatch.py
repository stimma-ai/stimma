"""The one tool-call path for runtime chats: admission → ledger → tool → items → receipt.

Harness drivers reach it over MCP (the endpoint calls :func:`call`); an
in-process driver calls :func:`call` directly with the same arguments. A tool
the app screen or the chat's caller runs (``hosts``) goes there instead, with
its own items and no ledger job. Every server call:

1. A call the harness retries with a tool_use_id already seen gets that
   call's receipt back (or waits for the running one); it never runs twice.
2. Passes the admission barrier (``admission``): a Stop or an open pause
   refuses it; ``ask_user`` or a call that needs permission records the
   pause and its card, fences the chat and returns at once. A delegated
   task's own session (a grant with ``approvals="wait"``) or a Claude Code
   subagent's call can't pause the chat: its call puts the same card up and
   waits in place for the answer; a retry of it while the card is up waits
   on that same card.
3. Gets a job row and a tool_call item, then runs under the ledger in a task
   of its own (with the job set as the context for generation intents).
4. Its tool_result item and receipt are committed before the result is
   returned. Every result also lists the chat's work still running.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from core.logging import get_logger

from . import admission, intents
from .ledger import Receipt, ledger
from .mcp.grants import ChatGrant

log = get_logger(__name__)

Progress = Callable[[float, Optional[str]], Awaitable[None]]
PROGRESS_EVERY_SECONDS = 15.0
NO_CHAT_TEXT = "This chat is no longer available, so the call was not run."
DECLINED_TEXT = "The user declined this call, so it was not run."
STOPPED_ASKING_TEXT = "The task was stopped before the user answered, so this call was not run."
NO_ASKING_TEXT = "Error: This task can't ask the user anything; finish with what you have and say what you need."

# Who hears about pauses (the chat's actor): (chat_key, tool_use_id) -> None.
_pause_listeners: list[Callable[[tuple[str, int], str], None]] = []


def on_pause(callback: Callable[[tuple[str, int], str], None]) -> None:
    _pause_listeners.append(callback)


# A call the harness didn't name (no call id in the MCP request's ``_meta``) is named after
# its MCP session and request instead; the harness's own reports never carry that id.
UNNAMED_CALL_PREFIX = "mcp-"


def unnamed_call(tool_use_id: str) -> bool:
    return tool_use_id.startswith(UNNAMED_CALL_PREFIX)


def _notify_pause(chat_key: tuple[str, int], tool_use_id: str) -> None:
    for callback in list(_pause_listeners):
        try:
            callback(chat_key, tool_use_id)
        except Exception:  # noqa: BLE001 - a listener never breaks a call
            log.exception("pause listener failed")


def _ws():
    from utils.websocket import ws_manager
    return ws_manager


def receipt_from_result(name: str, result: str) -> Receipt:
    """Text and image blocks for a tool's result, the way Stimma's own loop shows them to the model."""
    is_error = isinstance(result, str) and result.startswith("Error")
    try:
        parsed = json.loads(result) if isinstance(result, str) else None
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict) and parsed.get("__view_image__"):
        from agent.v2.conversation import _build_view_image_result

        built = _build_view_image_result("", parsed)
        content = built.get("content")
        if isinstance(content, str):
            return Receipt.text(content, is_error=True)
        blocks = []
        for part in content or []:
            if part.get("type") == "text":
                blocks.append({"type": "text", "text": part["text"]})
            elif part.get("type") == "image_url":
                url = part["image_url"]["url"]
                header, _, data = url.partition(",")
                mime = header.removeprefix("data:").split(";")[0] or "image/jpeg"
                blocks.append({"type": "image", "mimeType": mime, "data": data})
        return Receipt(content=blocks)
    return Receipt.text(str(result), is_error=is_error)


async def _replay(session, job, receipt: Receipt) -> Receipt:
    """Only a resend needs pixels. The chat item owns the immutable snapshot."""
    # Keep the original recall handle without storing it twice or reporting a new display.
    receipt.job_id = job.id
    if not any(block.get("type") == "view_image" for block in receipt.content):
        return receipt  # Includes older inline image receipts.
    from sqlalchemy import select
    from database import ChatItem

    marker = await session.scalar(select(ChatItem.tool_result).where(
        ChatItem.chat_id == job.chat_id, ChatItem.tool_call_id == job.tool_use_id,
        ChatItem.item_type == "tool_result",
    ).order_by(ChatItem.id.desc()).limit(1))
    built = receipt_from_result(job.tool_name, marker) if marker else None
    image = next((c for c in built.content if c.get("type") == "image"), None) if built else None
    if image is None:
        unavailable = Receipt.text("Image no longer available.", is_error=True)
        unavailable.delivered = receipt.delivered
        return unavailable
    receipt.content = [image if c.get("type") == "view_image" else c for c in receipt.content]
    return receipt


def _with_active_jobs(receipt: Receipt, chat_id: int) -> Receipt:
    from agent.v2 import background as bg

    running = bg.list_runs(chat_id, include_finished=False)
    if not running:
        return receipt
    names = ", ".join(f'{r.id}{f" ({r.label})" if r.label else ""}' for r in running)
    note = (f"Still running in the background in this chat: {names}. Each reports back with a notification "
            "when it finishes; don't issue the same work again.")
    return Receipt(content=[*receipt.content, {"type": "text", "text": note}], is_error=receipt.is_error)


async def _with_finished_tasks(session, receipt: Receipt, chat_id: int) -> Receipt:
    """The receipt, with what background tasks that ended meanwhile reported.

    The agent is at work and hears it now. Left in the queue, each report would open a turn of its own
    after this one, about work the agent has long used. Taken in the caller's transaction: a report is
    in a receipt or in the queue, never both.
    """
    from . import inputs

    told = []
    for row in await inputs.queued(session, chat_id, kinds=("notification",)):
        if not (row.input_uid or "").startswith("note-bg-"):
            continue
        try:
            text = json.loads(row.payload or "{}").get("text")
        except (AttributeError, TypeError, ValueError):
            continue
        if not text:
            continue
        row.state, row.consumed_at = "consumed", datetime.utcnow()
        told.append({"type": "text", "text": text})
    if not told:
        return receipt
    return Receipt(content=[*receipt.content, *told], is_error=receipt.is_error)


async def _enabled_skills(session, chat_id: int, *, manual: Optional[list[str]] = None) -> list[str]:
    from sqlalchemy import select

    from database import ChatItem

    names = set()
    rows = await session.execute(select(ChatItem.item_metadata, ChatItem.message_text).where(
        ChatItem.chat_id == chat_id, ChatItem.item_type == "stimpack_injection").order_by(ChatItem.id))
    for meta, text in rows:
        try:
            data = json.loads(meta) if isinstance(meta, str) else (meta or {})
        except (TypeError, ValueError):
            continue
        # Agent-invoked skills already reach the harness in the tool receipt.
        if manual is not None and data.get("manual") and text:
            manual.append(text)
        name = data.get("skill_name") or data.get("stimpack_name")
        if name:
            names.add(name)
    return sorted(names)


async def call(grant: ChatGrant, tool_use_id: str, name: str, args: dict, *,
               progress: Optional[Progress] = None, model_slug: Optional[str] = None) -> Receipt:
    """Run one call for a chat grant and return what the model is given."""
    from core.profile_context import ProfileScope

    with ProfileScope(grant.profile_id):
        return await _call(grant, tool_use_id, name, args, progress, model_slug)


async def _call(grant: ChatGrant, tool_use_id: str, name: str, args: dict,
                progress: Optional[Progress], model_slug: Optional[str]) -> Receipt:
    from database import Chat
    from database_registry import get_database_registry

    from .tool_calls import (bind_tool_arguments, execution_workspace_dir, needs_permission, normalize_tool_args,
                             parse_tool_args, tool_scope)

    db = get_database_registry().get_database(grant.profile_id)
    chat_key = grant.chat_key
    g = admission.gate(chat_key)
    if not isinstance(args, dict):
        return Receipt.text(f"Error: The arguments for {name} must be a JSON object, so the call was not run.",
                            is_error=True)
    from .chat_tasks import TOOLS as CHAT_TOOLS
    if name in grant.hidden or (name in CHAT_TOOLS and _subagent_call(tool_use_id)):
        return Receipt.text(f"Error: {name} isn't available here, so the call was not run.", is_error=True)
    from . import hosts
    from .mcp.grants import grants

    if getattr(grant, "ephemeral", False) and not grants.is_live(grant):
        return Receipt.text(NO_CHAT_TEXT, is_error=True)

    host = hosts.host_of(grant, name)
    if host is None:
        return Receipt.text(f"Error: There's no tool named {name} here, so the call was not run.", is_error=True)
    if host != "server":
        # Run by the app screen that owns the chat, or by the code that opened it: no ledger job.
        return await hosts.call(grant, tool_use_id, name, args, host=host, progress=progress)
    # Read once as the tool runs them: the permission check, its card, the job
    # row and the call itself all use these.
    args = normalize_tool_args(name, args)
    args_json = json.dumps(args)

    # A resend of a call whose card is up joins it here, before any await could let that card go.
    asking = g.asking.get(tool_use_id)
    if asking is not None:
        asking.waiters += 1
    try:
        async with db.async_session_maker() as session:
            chat = await session.get(Chat, grant.chat_id)
            if chat is None or chat.deleted_at is not None:
                return Receipt.text(NO_CHAT_TEXT, is_error=True)

            async with g.lock:
                if asking is not None or tool_use_id in g.asking:
                    # The same call again while its card is up (the session's client gave up
                    # waiting and resent it): it waits on that card, and runs at most once.
                    running = None
                    if asking is None:
                        asking = g.asking[tool_use_id]
                        asking.waiters += 1
                elif (existing := await ledger.find(session, chat.id, tool_use_id)) is not None:
                    receipt = Receipt.from_json(existing.receipt)
                    running = ledger.running(grant.profile_id, existing.id)
                    if receipt is None and running is not None:
                        pass  # waited for below, outside the lock
                    elif receipt is not None:
                        return await _replay(session, existing, receipt)
                    else:
                        return Receipt.text("Error: This call was interrupted before it finished; check its effects "
                                            "before issuing it again.", is_error=True)
                else:
                    running = None
                    if g.fenced:
                        text = admission.STOPPED_TEXT if g.reason == "stop" else admission.PAUSED_TEXT
                        await admission.record_refusal(session, chat.id, generation=grant.generation,
                                                       tool_use_id=tool_use_id, name=name, args=args, text=text)
                        return Receipt.text(text, is_error=True)
                    if await admission.open_pause(session, chat.id) is not None:
                        await admission.record_refusal(session, chat.id, generation=grant.generation,
                                                       tool_use_id=tool_use_id, name=name, args=args,
                                                       text=admission.PAUSED_TEXT)
                        return Receipt.text(admission.PAUSED_TEXT, is_error=True)

                    workspace_dir = str(execution_workspace_dir(chat))
                    if name == "mcp":
                        args_json = await bind_tool_arguments(name, args_json, chat, session)
                        args = parse_tool_args(args_json)
                    pause_kind = None
                    if name == "ask_user":
                        pause_kind = "ask_user"
                    elif await needs_permission(name, args_json, chat, session, workspace_dir):
                        pause_kind = "permission"
                    in_place = grant.approvals == "wait" or (pause_kind is not None and _subagent_call(tool_use_id))
                    if pause_kind == "ask_user" and in_place:
                        return Receipt.text(NO_ASKING_TEXT, is_error=True)
                    if pause_kind is not None and in_place:
                        # The card goes up and is waited on outside the lock; recorded here
                        # first, so a retry of this call finds it.
                        asking = _AskInPlace(g, grant, tool_use_id, name, args, args_json, model_slug)
                    elif pause_kind is not None:
                        await admission.record_pause(session, _ws(), chat, kind=pause_kind, tool_use_id=tool_use_id,
                                                     name=name, args=args, workspace_dir=workspace_dir,
                                                     generation=grant.generation)
                        admission.fence(chat_key, "pause")
                        g.paused.add(tool_use_id)
                        # Siblings already running finish in the background and report back.
                        await ledger.set_decision(session, chat.id, "detach")
                        await session.commit()
                        for sibling in ledger.running_for_chat(chat_key):
                            await ledger.detach(sibling.key, reason="pause", wake=False)
                        _notify_pause(chat_key, tool_use_id)
                        return Receipt.text(admission.ASK_TEXT if pause_kind == "ask_user"
                                            else admission.PERMISSION_TEXT)

                    else:
                        running = await _start_job(session, chat, grant, tool_use_id, name, args, args_json,
                                                   workspace_dir, tool_scope(chat), model_slug)

        if asking is not None:
            refused = await asyncio.shield(asking.task)
            if refused is not None:
                return refused
            running = await asking.start()
            if isinstance(running, Receipt):
                return running
    finally:
        if asking is not None:
            asking.release()
    return await _await_job(running, progress)


class _AskInPlace:
    """One call's card waited on in place, shared by every request for that call.

    Requests are counted under the gate's lock. A request that goes away (its
    client gave up) leaves the card up for the others; when the last one goes,
    the call is forgotten and a card still up closes, as it did for one. What
    runs, once allowed, is the call the card showed.
    """

    def __init__(self, g: admission.Gate, grant: ChatGrant, tool_use_id: str, name: str, args: dict,
                 args_json: str, model_slug: Optional[str]) -> None:
        self.g, self.grant, self.tool_use_id = g, grant, tool_use_id
        self.name, self.args, self.args_json, self.model_slug = name, args, args_json, model_slug
        self.running = None
        self.waiters = 1
        self.task = asyncio.create_task(_answer_in_place(grant, name, args))
        g.asking[tool_use_id] = self

    def release(self) -> None:
        self.waiters -= 1
        if self.waiters > 0:
            return
        if self.g.asking.get(self.tool_use_id) is self:
            del self.g.asking[self.tool_use_id]
        if not self.task.done():
            self.task.cancel()

    async def start(self):
        """The allowed call's job, started once: every request gets that one, or a receipt saying why not."""
        from database import Chat
        from database_registry import get_database_registry

        from .tool_calls import execution_workspace_dir, tool_scope

        async with self.g.lock:
            if self.running is not None:
                return self.running
            if self.g.fenced:
                return Receipt.text(admission.STOPPED_TEXT if self.g.reason == "stop" else admission.PAUSED_TEXT,
                                    is_error=True)
            db = get_database_registry().get_database(self.grant.profile_id)
            async with db.async_session_maker() as session:
                chat = await session.get(Chat, self.grant.chat_id)
                if chat is None or chat.deleted_at is not None:
                    return Receipt.text(NO_CHAT_TEXT, is_error=True)
                self.running = await _start_job(
                    session, chat, self.grant, self.tool_use_id, self.name, self.args, self.args_json,
                    str(execution_workspace_dir(chat)), tool_scope(chat), self.model_slug, approved=True)
            return self.running


def _subagent_call(tool_use_id: str) -> bool:
    """A call a Claude Code subagent made (a delegated task on a Claude plan), over the chat's own grant."""
    from .drivers.claude import is_subagent_call

    return is_subagent_call(tool_use_id)


async def _answer_in_place(grant: ChatGrant, name: str, args: dict) -> Optional[Receipt]:
    """The user's answer to a delegated task's call: None when allowed, else the call's receipt."""
    answer = await _ask_in_place(grant, grant.chat_id, name, args)
    if answer is None:
        return Receipt.text(STOPPED_ASKING_TEXT, is_error=True)
    if answer.get("timed_out"):
        from agent.v2.tool_permission_gate import APPROVAL_WAIT_SECONDS
        return Receipt.text(f"The user didn't answer the request to allow this call within "
                            f"{round(APPROVAL_WAIT_SECONDS / 60)} minutes, so it was not run.",
                            is_error=True)
    if not answer.get("approved"):
        return Receipt.text(DECLINED_TEXT, is_error=True)
    return None


async def _start_job(session, chat, grant: ChatGrant, tool_use_id: str, name: str, args: dict, args_json: str,
                     workspace_dir: str, scope: str, model_slug: Optional[str], *, approved: bool = False):
    """The call's job row and tool_call item, then the call itself under the ledger."""
    from database import ChatItem

    job = ledger.new_row(chat.id, grant.generation, tool_use_id, name, args, state="running")
    session.add(job)
    await session.flush()
    from agent.v2.service import _enrich_tool_args
    call_item = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name=name,
                         tool_call_id=tool_use_id, tool_args=_enrich_tool_args(name, args_json),
                         item_metadata=json.dumps({"runtime_job": job.id}))
    session.add(call_item)
    await session.commit()
    await _ws().broadcast("chat_item_created", {"chat_id": chat.id, "item": call_item.to_dict()})
    return ledger.start(job.id, grant.chat_key, name, _work(
        grant, job.id, tool_use_id, name, args_json, call_item.id, workspace_dir, scope, model_slug,
        approved=approved), grant_id=grant.grant_id)


async def _ask_in_place(grant: ChatGrant, chat_id: int, name: str, args: dict) -> Optional[dict]:
    """The chat's permission card for a delegated task's call, waited on where the call is.

    Returns the answer, None when the task was stopped first, or a
    ``timed_out`` answer when nobody answered in time.
    """
    from agent.v2.tool_permission_gate import await_call_approval
    from database_registry import get_database_registry

    from .delegation import task_for_grant

    task = task_for_grant(grant.grant_id)
    db = get_database_registry().get_database(grant.profile_id)
    if task is not None:
        task.asking += 1
    try:
        return await await_call_approval(
            chat_id=chat_id, name=name, args=args,
            session_maker=db.async_session_maker,
            stopped=task.stopped if task is not None else (lambda: False),
        )
    finally:
        if task is not None:
            task.asking -= 1


def _work(grant: ChatGrant, job_id: int, tool_use_id: str, name: str, args_json: str, call_item_id: int,
          workspace_dir: str, scope: str, model_slug: Optional[str], *, approved: bool = False):
    async def work() -> Receipt:
        from core.profile_context import ProfileScope
        from database import Chat
        from database_registry import get_database_registry

        from agent.v2.service import _on_background_finished
        from agent.v2.workspace import get_project_workspace

        from .tool_calls import execute_tool

        db = get_database_registry().get_database(grant.profile_id)
        token = intents.current_job.set(intents.JobContext(grant.profile_id, grant.chat_id, job_id))
        written: list[Receipt] = []
        shown_media_ids: set[int] = set()

        async def record(session, result: str) -> None:
            # In the transaction that saves the tool_result item: the receipt
            # and the chat's history never disagree, even across a crash.
            receipt, state, bg_id = _settle(name, result, grant.chat_id)
            # A helper works in the same chat, but the report is for the agent that started the work.
            if state != "detached" and not grant.child and not grant.ephemeral and not _subagent_call(tool_use_id):
                receipt = await _with_finished_tasks(session, receipt, grant.chat_id)
            stored = receipt
            if name == "view_image":
                stored = Receipt([{"type": "view_image"} if c.get("type") == "image" else c
                                  for c in receipt.content], is_error=receipt.is_error)
            await ledger.write_receipt(session, job_id, stored, state, bg_id=bg_id,
                                       clear_args=state == "done" and not approved)
            written.append(receipt)

        try:
            with ProfileScope(grant.profile_id):
                async with db.async_session_maker() as session:
                    # A kill can land before the tool starts (its job row already
                    # reads running), so the receipt below covers the setup too.
                    try:
                        chat = await session.get(Chat, grant.chat_id)
                        project_dir = get_project_workspace(chat.project_id) if chat else None
                        enabled = await _enabled_skills(session, grant.chat_id)
                        result = await execute_tool(
                            name, args_json, tool_use_id, grant.chat_id, workspace_dir,
                            str(project_dir) if project_dir else None, session, _ws(),
                            chat=chat, call_item_id=call_item_id, shown_media_ids=shown_media_ids,
                            enabled_stimpacks=enabled or None, effective_model_slug=model_slug,
                            native_shell_approved=approved, has_pending_input=lambda: False,
                            on_background_finished=_on_background_finished,
                            on_result=record,
                        )
                    except asyncio.CancelledError:
                        # Killed (Stop, or a harness cancel with no detach decision). A
                        # result already committed with its item stands.
                        from database import RuntimeJob

                        from .actor import shutting_down
                        if shutting_down():
                            # Lost with the process, not stopped: left running, the next start
                            # settles it as interrupted and tells the chat it was cut off.
                            raise
                        async with db.async_session_maker() as fresh:
                            row = await fresh.get(RuntimeJob, job_id)
                            if row is not None and row.receipt is None:
                                await ledger.write_receipt(fresh, job_id, Receipt.text(
                                    "Error: Stopped before it finished.", is_error=True), "cancelled")
                                await fresh.commit()
                        raise
                    if written:
                        written[-1].showed_media = bool(shown_media_ids)
                        written[-1].job_id = job_id
                        return written[-1]
                    # The tool saved no result item (it shouldn't happen): the receipt alone.
                    receipt, state, bg_id = _settle(name, result, grant.chat_id)
                    await ledger.write_receipt(session, job_id, receipt, state, bg_id=bg_id)
                    await session.commit()
                    return receipt
        finally:
            intents.current_job.reset(token)

    return work


def _settle(name: str, result: str, chat_id: int) -> tuple[Receipt, str, Optional[str]]:
    """A finished call's receipt, its job state and (when it moved to the background) its handle."""
    from agent.v2 import background as bg

    detached = bg.DETACHED_CLAIM_RE.search(result or "")
    if detached:
        state = "detached"
    elif isinstance(result, str) and result.startswith("Error"):
        state = "failed"
    else:
        state = "done"
    receipt = _with_active_jobs(receipt_from_result(name, result), chat_id)
    return receipt, state, detached.group(1) if detached else None


async def _await_job(running, progress: Optional[Progress]) -> Receipt:
    """Wait for a job under the ledger; a cancel here carries out the job's decision, never kills blindly."""
    started = time.monotonic()
    try:
        while True:
            done, _ = await asyncio.wait({running.task}, timeout=PROGRESS_EVERY_SECONDS)
            if done:
                break
            if progress is not None:
                try:
                    await progress(time.monotonic() - started, "working")
                except Exception:  # noqa: BLE001 - progress is best effort
                    pass
    except asyncio.CancelledError:
        await asyncio.shield(_carry_out_decision(running.key))
        raise
    from agent.hitl import HumanActionRequired

    try:
        receipt = running.task.result()
    except asyncio.CancelledError:
        return Receipt.text("Error: Stopped before it finished.", is_error=True)
    except HumanActionRequired:
        # A delegated task stopped for a permission inside it: the chat pauses
        # for that card, and approving resumes the task from there.
        from .answers import delegate_paused
        return await delegate_paused(running.job_id, running.chat_key)
    except Exception as exc:  # noqa: BLE001 - execute_tool turns tool errors into results already
        log.error("runtime job failed", job=running.job_id, error=type(exc).__name__)
        return Receipt.text(f"Error: {type(exc).__name__}: {exc}", is_error=True)
    return receipt


async def _carry_out_decision(key: tuple[str, int]) -> None:
    from core.profile_context import ProfileScope
    from database_registry import get_database_registry

    profile_id, job_id = key
    if ledger.running(profile_id, job_id) is None:
        return
    with ProfileScope(profile_id):
        db = get_database_registry().get_database(profile_id)
        async with db.async_session_maker() as session:
            await ledger.canceled_by_harness(session, key)


def is_our_result(receipt: Receipt, committed_text: str) -> bool:
    """Whether the result the harness committed is this receipt, not its own stand-in.

    When a call is interrupted, the harness commits a result of its own
    ("the user doesn't want to proceed") in place of ours; that one doesn't
    count as delivered.
    """
    ours = "\n".join(c.get("text", "") for c in receipt.content if c.get("type") == "text").strip()
    theirs = (committed_text or "").strip()
    if not ours:
        return True  # images only: nothing of ours to compare, and the harness has no image stand-in
    return ours == theirs or ours[:200] in theirs


async def confirm_delivered(grant: ChatGrant, tool_use_id: str, committed_text: str) -> bool:
    """The harness committed a result for this call: mark the receipt delivered if it was ours.

    Only this (the harness's own record of the result) counts as delivery;
    the MCP response going out doesn't, since it can be lost. Returns
    whether the receipt is now delivered.
    """
    from database_registry import get_database_registry

    db = get_database_registry().get_database(grant.profile_id)
    async with db.async_session_maker() as session:
        job = await ledger.find(session, grant.chat_id, tool_use_id)
        receipt = Receipt.from_json(job.receipt) if job is not None else None
        if receipt is None or not is_our_result(receipt, committed_text):
            return False
        await ledger.mark_delivered(session, job.id)
        return True


def workspace_path(grant: ChatGrant) -> Path:
    return Path(grant.workspace_dir)
