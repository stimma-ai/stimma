"""Durable acceptance and shared agent/tool execution; retries never replay work."""

from __future__ import annotations
import asyncio
from contextvars import ContextVar
from datetime import datetime
import hashlib
import json
import uuid
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from database import Chat, ChatItem
from database_registry import get_database_registry
from core.profile_context import ProfileScope
from .access import access, Caller, McpError
from .models import McpOperation

execution_caller: ContextVar[Caller | None] = ContextVar("mcp_execution", default=None)
execution_chat: ContextVar[int | None] = ContextVar("mcp_execution_chat", default=None)
_tasks: dict[tuple[str, str], asyncio.Task] = {}
_locks: dict[str, asyncio.Lock] = {}
_callers: dict[tuple[str, str], Caller] = {}
_revoked: set[tuple[str, str]] = set()
# Jobs whose cancel also stops the chat's turn: the caller canceled the job or
# lost access. A desktop takeover cancels the job but leaves the turn running.
_stop_turn: set[tuple[str, str]] = set()


def _cancel(profile_id, job_id, *, stop_turn: bool) -> None:
    task = _tasks.get((profile_id, job_id))
    if task:
        if stop_turn:
            _stop_turn.add((profile_id, job_id))
        task.cancel()


async def _stop_chat_turn(profile_id, chat_id) -> None:
    """Hard-stop the chat's turn (its actor), as Stop does; nothing more is asked of the model."""
    if chat_id is None:
        return
    from agent_runtime.actor import actors

    found = actors.existing(profile_id, chat_id)
    if found is not None and (found.running or (found.task is not None and not found.task.done())):
        await found.stop(keep_generating=False)


def check_execution():
    caller = execution_caller.get()
    if caller:
        _, _, stamp = access.stamp(caller.profile_id)
        if stamp != caller.stamp or caller.key in _revoked:
            raise McpError(
                "access_revoked", "This connection was locked or removed, so its jobs were cancelled."
            )


class AtomicSession(AsyncSession):
    """Domain helpers may flush, but receipt and mutation commit together."""

    async def commit(self):
        await self.flush()

    async def finish(self):
        await super().commit()


def lock_for(profile):
    return _locks.setdefault(profile, asyncio.Lock())


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def envelope(caller, job):
    result = json.loads(job.result_json) if job.result_json else None
    progress = {}
    if job.operation == "tools_run":
        items = (result or {}).get("items", [])
        args = json.loads(job.input_json)
        if args:
            total = len(args.get("batch") or [args.get("parameters", {})]) + len(args.get("chain", []))
        else:
            # A desktop takeover changes state even after inputs were retired.
            total = len(items)
        progress = {"progress": {"total": total, "completed": sum(i.get("state") == "succeeded" for i in items), "failed": sum(i.get("state") == "failed" for i in items), "interrupted": sum(i.get("state") == "interrupted" for i in items), "remaining": max(0, total - len(items)), "active_index": (result or {}).get("active_index") if job.state in ("running", "input_required") else None}}
    return {
        **progress,
        "job_ref": access.ref(caller, "job", job.id),
        "state": job.state,
        "controller_version": job.controller_version,
        "chat_ref": access.ref(caller, "chat", job.chat_id) if job.chat_id else None,
        "result": result,
    }


async def receipt(session, operation, key, args, caller):
    existing = (
        await session.execute(
            select(McpOperation).where(
                McpOperation.operation == operation,
                McpOperation.request_key == f"{caller.client_id}:{key}",
            )
        )
    ).scalar_one_or_none()
    if existing and existing.input_hash != fingerprint(args):
        raise McpError(
            "request_key_conflict",
            "Use a new request_key for intentionally changed input.",
        )
    return existing


async def mutate(caller, name, key, args, fn):
    db = get_database_registry().get_database(caller.profile_id)
    async with lock_for(caller.profile_id):
        async with AtomicSession(db.async_engine, expire_on_commit=False) as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            old = await receipt(session, name, key, args, caller)
            if old:
                return json.loads(old.result_json)
            from utils.websocket import defer_broadcasts

            async with defer_broadcasts():
                value = await fn(session)
                row = McpOperation(
                    id=uuid.uuid4().hex,
                    client_id=caller.client_id,
                    operation=name,
                    request_key=f"{caller.client_id}:{key}",
                    input_hash=fingerprint(args),
                    input_json="{}",  # A receipt replays by input hash and result.
                    state="succeeded",
                    result_json=json.dumps(value),
                )
                session.add(row)
                await session.finish()
            return value


async def prepare_references(caller, session, references):
    from .workspace import media_row

    pinned, notes = [], []
    for reference in references:
        row = await media_row(caller, reference["ref"], session)
        pinned.append(access.ref(caller, "media", row.id))
        notes.append(f"Media {row.id}: {reference.get('role', 'reference')} {reference.get('note', '')}")
    return pinned, "\n".join(notes)


async def accept(caller, name, key, args):
    db = get_database_registry().get_database(caller.profile_id)
    async with lock_for(caller.profile_id):
        async with db.async_session_maker() as session:
            old = await receipt(session, name, key, args, caller)
            if old:
                return envelope(caller, old)
            payload = dict(args)
            from .workspace import (
                tool_descriptor,
                tool_version,
                tool_parameters,
                task_types,
            )

            if name == "content_update":
                from .content import prepare_job

                payload = await prepare_job(caller, args, session)
            if name == "tools_run":
                if "target_asset_ref" in args:
                    from container_service import CONTAINER_TYPES
                    from .content import revision_target

                    if not args.get("expected_current_revision") or len(args.get("batch", [])) > 1:
                        raise McpError("invalid_arguments", "Saving a version requires one result and expected_current_revision.")
                    target = await revision_target(caller, args, session)
                    if target.asset_type in CONTAINER_TYPES:
                        raise McpError("invalid_arguments", "Use content_update to revise a container.")
                elif "expected_current_revision" in args or "note" in args:
                    raise McpError("invalid_arguments", "Supply target_asset_ref for a version.")
                if "batch" not in args and "parameters" not in args:
                    raise McpError("invalid_arguments", "Supply parameters for one run, or batch containing complete parameter objects.")
                if args.get("batch") and args.get("parameters"):
                    raise McpError("invalid_arguments", "Supply batch or parameters, not both. Batch entries are complete parameters, not patches.")
                if args.get("batch") and args.get("chain"):
                    raise McpError("invalid_arguments", "Choose a batch or a chain.")
                if "batch_labels" in args and (
                    not args.get("batch") or len(args["batch_labels"]) != len(args["batch"])
                ):
                    raise McpError("invalid_arguments", "batch_labels must have one label for each batch item.")
                payload = json.loads(json.dumps(args))
                steps = [
                    {
                        "tool_ref": args["tool_ref"],
                        "schema_version": args["schema_version"],
                        "task_type": args.get("task_type"),
                        "parameters": p,
                    }
                    for p in (payload.get("batch") or [payload["parameters"]])
                ] + payload.get("chain", [])
                for step in steps:
                    _, _, descriptor = await tool_descriptor(caller, step["tool_ref"])
                    if step.get("task_type") is not None and step["task_type"] not in task_types(descriptor):
                        raise McpError("invalid_arguments", "Use a task_type listed by tools_inspect.")
                    if tool_version(descriptor) != step["schema_version"]:
                        raise McpError(
                            "schema_changed",
                            "This tool's schema changed. Call tools_inspect again and use the new schema_version.",
                        )
                    pinned = await tool_parameters(
                        caller, descriptor, step["parameters"], session, pin=True,
                        from_previous=step.get("input_from_previous"),
                    )
                    step["parameters"].update(pinned)
            if args.get("references") or args.get("media_refs"):
                refs = [
                    *args.get("references", []),
                    *[{"ref": ref} for ref in args.get("media_refs", [])],
                ]
                payload["media_refs"], payload["_reference_notes"] = await prepare_references(caller, session, refs)
            for skill in args.get("skills", []):
                from agent.v2.stimpacks import find_skill

                if not find_skill(skill):
                    raise McpError(
                        "not_found", "A requested skill is unavailable in this profile."
                    )
            # Ordinary chats inherit real project/profile model and tool policy.
            from .workspace import live_project_id

            project_id = await live_project_id(caller, args.get("project_ref"), session)
            chat = Chat(
                name=args.get("title", args.get("brief", name))[:80],
                project_id=project_id,
                throttle="off",
                generation_settings=json.dumps({"mcp_origin": caller.client_id}),
            )
            session.add(chat)
            await session.flush()
            job = McpOperation(
                id=uuid.uuid4().hex,
                client_id=caller.client_id,
                operation=name,
                request_key=f"{caller.client_id}:{key}",
                input_hash=fingerprint(args),
                input_json=json.dumps(payload),
                state="queued",
                chat_id=chat.id,
            )
            session.add(job)
            if name == "agent_start":
                brief = args["brief"]
                if payload.get("_reference_notes"):
                    brief += "\n" + payload["_reference_notes"]
                if args.get("skills"):
                    brief += "\nUse these skills: " + ", ".join(args["skills"])
                if args.get("deliverables"):
                    brief += "\nDeliverables: " + json.dumps(args["deliverables"])
                if args.get("interaction") == "unattended":
                    brief += "\nWork unattended where possible. Park on essential questions and permissions."
                session.add(
                    ChatItem(
                        chat_id=chat.id,
                        item_type="user_message",
                        message_text=brief + FINAL_OUTPUT_INSTRUCTION,
                    )
                )
            await session.commit()
            result = envelope(caller, job)
        _revoked.discard(caller.key)
        spawn(caller, job.id)
        return result


# The agent reads its brief from the persisted user message, so this rides on
# every message an MCP caller sends: the first brief and each follow-up.
FINAL_OUTPUT_INSTRUCTION = (
    "\nMark the deliverables you produced with show(role='final'). End with a "
    "concise completion summary that states any unmet requirements or limitations."
)


def spawn(caller, job_id, response=None, message=None):
    _callers[caller.profile_id, job_id] = caller
    _tasks[caller.profile_id, job_id] = asyncio.create_task(
        run(caller, job_id, response=response, message=message)
    )


async def pending_interaction(session, chat_id):
    requests = (
        await session.scalars(
            select(ChatItem)
            .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "hitl_request")
            .order_by(ChatItem.id.desc())
            .limit(100)
        )
    ).all()
    if not requests:
        return None
    responses = (
        await session.scalars(
            select(ChatItem).where(
                ChatItem.chat_id == chat_id,
                ChatItem.item_type == "hitl_response",
                ChatItem.id > requests[-1].id,
            )
        )
    ).all()
    def answered(row):
        meta = json.loads(row.item_metadata or "{}")
        return meta.get("_mcp_interaction_id") or meta.get("request_item_id")

    exact = {answered(row) for row in responses}
    generic_after = max(
        (row.id for row in responses if not answered(row)),
        default=0,
    )
    return next(
        (row for row in requests if row.id not in exact and row.id > generic_after
         and not json.loads(row.item_metadata or "{}").get("closed")),
        None,
    )


def interaction_answer(pending, response):
    """Translate the advertised choices into the same text the app submits."""
    card = json.loads(pending.item_metadata or "{}")
    if card.get("type") == "v2_tool_permission":
        if "approved" not in response or "answer" in response or "choice_indices" in response:
            raise McpError("invalid_arguments", "Relay the user's decision with approved true or false.")
        return {"approved": response["approved"], "scope": "once"}
    if card.get("type") != "ask_user":
        raise McpError("invalid_arguments", "This interaction requires the Stimma app.")
    if "approved" in response or ("choice_indices" in response) == ("answer" in response):
        raise McpError("invalid_arguments", "Supply answer text or one choice index per question.")
    if "answer" in response:
        if not response["answer"].strip():
            raise McpError("invalid_arguments", "Supply a nonempty answer.")
        return {"answer": response["answer"]}
    grouped = card.get("ask_questions")
    questions = grouped or [{"options": card.get("ask_options")}]
    if len(questions) != len(response["choice_indices"]):
        raise McpError("invalid_arguments", "Supply one zero-based choice index per question in order.")
    lines = []
    for question, index in zip(questions, response["choice_indices"]):
        options = question.get("options") or []
        if index >= len(options):
            raise McpError("invalid_arguments", "Choice index out of range. Use answer text for a free-form response.")
        label = options[index]["label"]
        lines.append(f"{question['question']}: {label}" if grouped else label)
    return {"answer": "\n".join(lines)}


async def run(caller, job_id, *, response=None, message=None):
    token = execution_caller.set(caller)
    db = get_database_registry().get_database(caller.profile_id)
    with ProfileScope(caller.profile_id):
        try:
            check_execution()
            async with db.async_session_maker() as session:
                job = await session.get(McpOperation, job_id)
                job.state = "running"
                await session.commit()
                chat = await session.get(Chat, job.chat_id)
                execution_chat.set(chat.id)
                start_item_id = await session.scalar(
                    select(func.coalesce(func.max(ChatItem.id), 0)).where(
                        ChatItem.chat_id == chat.id
                    )
                )
                from .workspace import refresh_custom_tools

                await refresh_custom_tools()
                args = json.loads(job.input_json)
                from utils.websocket import ws_manager

                await ws_manager.broadcast("chat_created", {"chat": chat.to_dict()})
                if response is not None:
                    from routes.chats import apply_human_response, HITLResponseRequest

                    # The job's state is read from the finished turn.
                    await apply_human_response(
                        chat.id, HITLResponseRequest(**response), session, wait=True
                    )
                elif job.operation == "agent_start":
                    from agent import run_agent

                    refs = [
                        int(access.resolve(caller, ref, "media"))
                        for ref in args.get("media_refs", [])
                    ]
                    brief = message or args["brief"]
                    if not message:
                        if args.get("_reference_notes"):
                            brief += "\n" + args["_reference_notes"]
                        if args.get("skills"):
                            brief += "\nUse these skills: " + ", ".join(args["skills"])
                        if args.get("deliverables"):
                            brief += "\nDeliverables: " + json.dumps(
                                args["deliverables"]
                            )
                        if args.get("interaction") == "unattended":
                            brief += "\nWork unattended where possible. Park on essential questions and permissions."
                    await run_agent(
                        chat=chat,
                        user_message=brief,
                        session=session,
                        ws_manager=ws_manager,
                        selected_media_ids=refs,
                    )
                elif job.operation == "tools_run":
                    from .workspace import execute_tools

                    job.result_json = json.dumps(
                        await execute_tools(caller, args, session, chat, job)
                    )
                elif job.operation == "content_update":
                    from .content import update

                    job.result_json = json.dumps(
                        await update(caller, args, session, chat)
                    )
                elif job.operation.startswith("bound:"):
                    from .operations import FAMILIES

                    _, family, action = job.operation.split(":", 2)
                    binding = FAMILIES[family][1][action]
                    value = await binding.run(caller, args, session)
                    job.result_json = json.dumps(value)
                check_execution()
                await session.refresh(job, ["state"])
                if job.state not in ("cancelled", "control_changed"):
                    pending = await pending_interaction(session, chat.id)
                    failed = await session.scalar(
                        select(ChatItem.id)
                        .where(
                            ChatItem.chat_id == chat.id,
                            ChatItem.id > start_item_id,
                            ChatItem.item_type == "error",
                        )
                        .limit(1)
                    )
                    partial_failure = (
                        job.result_json
                        and any(
                            i.get("state") in ("failed", "interrupted")
                            for i in json.loads(job.result_json).get("items", [])
                            if isinstance(i, dict)
                        )
                        if job.operation == "tools_run"
                        else False
                    )
                    job.state = (
                        "failed"
                        if failed or partial_failure
                        else "input_required"
                        if pending
                        else "succeeded"
                    )
                    if job.operation == "agent_start":
                        job.result_json = json.dumps(await agent_result(caller, session, job))
                    elif job.state == "succeeded":
                        # Every step now has a result. Only failed runs can retry.
                        job.input_json = "{}"
                    job.updated_at = datetime.utcnow()
                    await session.commit()
        except asyncio.CancelledError:
            if (caller.profile_id, job_id) in _stop_turn:
                await asyncio.shield(_stop_chat_turn(caller.profile_id, execution_chat.get()))
            await set_state(caller, job_id, "cancelled")
        except Exception as exc:
            code = exc.code if isinstance(exc, McpError) else "execution_failed"
            # No raw provider exceptions, prompts, paths or credentials in MCP errors.
            await set_state(
                caller,
                job_id,
                "failed",
                {
                    "code": code,
                    "message": exc.message if isinstance(exc, McpError) else "Execution stopped. Inspect the chat for details.",
                },
            )
        finally:
            execution_caller.reset(token)
            _tasks.pop((caller.profile_id, job_id), None)
            _stop_turn.discard((caller.profile_id, job_id))
            if "job" in locals() and job.state != "input_required":
                _callers.pop((caller.profile_id, job_id), None)


async def agent_result(caller, session, job):
    """Report explicit final displays from this turn, never guess from prose."""
    from database import AssetRevision, MediaItem

    args = json.loads(job.input_json)
    items = list(await session.scalars(select(ChatItem).where(
        ChatItem.chat_id == job.chat_id,
        ChatItem.id > args.get("_turn_start_after", 0),
        ChatItem.item_type.in_(["media_display", "assistant_message", "error"]),
    ).order_by(ChatItem.id)))
    finals = {}
    summary = ""
    shortfalls = []
    for item in items:
        if item.item_type == "assistant_message" and item.message_text:
            summary = item.message_text
        if item.item_type == "error" and item.message_text:
            shortfalls.append(item.message_text)
        if item.item_type != "media_display" or item.show_role != "final":
            continue
        mids = json.loads(item.media_ids or "[]") or ([item.media_id] if item.media_id else [])
        for mid in mids:
            revision = await session.scalar(select(AssetRevision).where(
                AssetRevision.primary_media_id == mid, AssetRevision.deleted_at.is_(None),
            ))
            media = await session.get(MediaItem, mid)
            if not revision or not media or media.deleted_at:
                continue
            # A later final revision of the same asset supersedes its earlier
            # display within this turn; independent deliverables all remain.
            finals[revision.asset_id] = {
                "asset_ref": access.ref(caller, "asset", revision.asset_id),
                "revision_ref": access.ref(caller, "revision", revision.id),
                "media_ref": access.ref(caller, "media", mid),
                "format": media.file_format, "width": media.width, "height": media.height,
            }
    expected = args.get("deliverables", {}).get("count")
    if job.state != "input_required" and expected and len(finals) < expected:
        shortfalls.append(f"Requested {expected} outputs; the agent marked {len(finals)} final.")
    return {"outputs": list(finals.values()), "summary": summary, "shortfalls": shortfalls}


async def set_state(caller, job_id, state, result=None):
    db = get_database_registry().get_database(caller.profile_id)
    async with db.async_session_maker() as session:
        job = await session.get(McpOperation, job_id)
        if job and job.state != "control_changed":
            job.state, job.updated_at = state, datetime.utcnow()
            if job.operation == "agent_start":
                result = {**(result or {}), **await agent_result(caller, session, job)}
            if result:
                job.result_json = json.dumps({**(json.loads(job.result_json) if job.result_json else {}), **result})
            await session.commit()


async def get(caller, job_ref, after=0):
    job_id = access.resolve(caller, job_ref, "job")
    db = get_database_registry().get_database(caller.profile_id)
    # Before the row is read: a job saves how it ended and only then leaves _callers. The other way
    # round, one that ends in between looks unfinished with nobody running it.
    alive = (caller.profile_id, job_id) in _callers
    async with db.async_session_maker() as session:
        job = await session.get(McpOperation, job_id)
        if not job or job.deleted_at or job.client_id != caller.client_id:
            raise McpError("not_found", "Job is unavailable.")
        if job.state in ("queued", "running", "input_required") and not alive:
            job.state = "interrupted"
            job.result_json = json.dumps(
                {
                    "code": "execution_outcome_unknown",
                    "message": "The backend restarted. Inspect retained outputs; work was not replayed.",
                    **(json.loads(job.result_json) if job.result_json else {}),
                    **(await agent_result(caller, session, job) if job.operation == "agent_start" else {}),
                }
            )
            await session.commit()
        output = envelope(caller, job)
        if job.chat_id and job.state != "control_changed" and job.operation in ("agent_start", "tools_run"):
            from .operations import present

            items = list(
                (
                    await session.scalars(
                        select(ChatItem)
                        .where(
                            ChatItem.chat_id == job.chat_id,
                            ChatItem.id > after,
                            ChatItem.item_type.in_(
                                [
                                    "user_message",
                                    "assistant_message",
                                    "media_display",
                                    "hitl_request",
                                    "hitl_response",
                                    "error",
                                ]
                            ),
                        )
                        .order_by(ChatItem.id)
                        .limit(100)
                    )
                ).all()
            )
            output["events"] = [
                present(
                    caller,
                    {
                        "id": i.id,
                        "type": i.item_type,
                        "text": i.message_text,
                        "show_role": i.show_role,
                        "asset_ids": json.loads(i.asset_ids or "[]"),
                        "media_ids": json.loads(i.media_ids or "[]"),
                        "metadata": json.loads(i.item_metadata)
                        if i.item_metadata
                        else None,
                    },
                    "chat_item",
                )
                for i in items
            ]
            output["next_cursor"] = items[-1].id if items else after
            pending = await pending_interaction(session, job.chat_id)
            if pending and job.state not in (
                "cancelled",
                "failed",
                "interrupted",
                "control_changed",
            ):
                output["state"] = "input_required"
                ref = access.ref(caller, "interaction", pending.id)
                output["interaction"] = {
                    "ref": ref,
                    "interaction_ref": ref,
                    "version": 1,
                    "request": present(
                        caller, json.loads(pending.item_metadata or "{}")
                    ),
                }
        return output


async def control(
    caller, job_ref, version, key, message=None, interaction_ref=None, response=None, references=None
):
    job_id = access.resolve(caller, job_ref, "job")
    args = {
        "job_ref": job_ref,
        "version": version,
        "message": message,
        "interaction_ref": interaction_ref,
        "response": response,
        **({"references": references} if references is not None else {}),
    }
    db = get_database_registry().get_database(caller.profile_id)
    async with lock_for(caller.profile_id):
        async with db.async_session_maker() as session:
            old = await receipt(session, "job_control", key, args, caller)
            if old:
                return json.loads(old.result_json)
            job = await session.get(McpOperation, job_id)
            if not job or job.deleted_at or job.client_id != caller.client_id:
                raise McpError("not_found", "Job is unavailable.")
            if job.controller_version != version or job.state in (
                "control_changed",
                "cancelled",
                "interrupted",
            ):
                raise McpError(
                    "control_changed",
                    "The job changed since you last read it. Call jobs_get and use the new controller_version.",
                )
            pending = await pending_interaction(session, job.chat_id)
            if interaction_ref is not None:
                interaction_id = int(
                    access.resolve(caller, interaction_ref, "interaction")
                )
                if not pending or pending.id != interaction_id:
                    raise McpError(
                        "control_changed",
                        "This question has already been answered or replaced.",
                    )
                response = interaction_answer(pending, response)
            elif pending:
                raise McpError(
                    "input_required", "This job is waiting on a question; answer it with interaction_respond first."
                )
            active = _tasks.get((caller.profile_id, job_id))
            inprocess = (
                json.loads(pending.item_metadata or "{}")
                .get("v2_tool_args", {})
                .get("_inprocess_request_id")
                if pending
                else None
            )
            if inprocess:
                from agent.v2.tool_permission_gate import is_pending_permission

                if not is_pending_permission(inprocess):
                    raise McpError(
                        "control_changed",
                        "This question is no longer waiting for an answer.",
                    )
            if active and not active.done() and not inprocess:
                raise McpError(
                    "job_running", "Wait for the current turn before continuing."
                )
            if message and job.operation != "agent_start":
                raise McpError(
                    "not_delegated",
                    "Only delegated agent jobs accept conversation follow-ups.",
                )
            if message:
                payload = json.loads(job.input_json)
                payload["media_refs"], notes = await prepare_references(caller, session, references or [])
                if notes:
                    message += "\n" + notes
                payload["_turn_start_after"] = await session.scalar(
                    select(func.coalesce(func.max(ChatItem.id), 0)).where(ChatItem.chat_id == job.chat_id)
                )
                # The original count belongs to the first brief, not a refinement.
                payload.pop("deliverables", None)
                job.input_json = json.dumps(payload)
                job.result_json = None
                session.add(
                    ChatItem(
                        chat_id=job.chat_id,
                        item_type="user_message",
                        message_text=message + FINAL_OUTPUT_INSTRUCTION,
                    )
                )
            job.controller_version += 1
            job.client_id = caller.client_id
            job.state = "running" if inprocess else "queued"
            result = envelope(caller, job)
            session.add(
                McpOperation(
                    id=uuid.uuid4().hex,
                    client_id=caller.client_id,
                    operation="job_control",
                    request_key=f"{caller.client_id}:{key}",
                    input_hash=fingerprint(args),
                    input_json="{}",  # A receipt replays by input hash and result.
                    state="succeeded",
                    result_json=json.dumps(result),
                )
            )
            if inprocess:
                from routes.chats import apply_human_response, HITLResponseRequest

                # The app commits the card response and our receipt together
                # before waking the blocked call. A rejected card commits neither.
                await apply_human_response(job.chat_id, HITLResponseRequest(
                    **response, request_item_id=pending.id), session, wait=True)
            else:
                await session.commit()
                _revoked.discard(caller.key)
                if response is not None and pending:
                    # Answer the exact request the caller was shown.
                    response = {**response, "request_item_id": pending.id}
                spawn(caller, job.id, response=response, message=message)
            return result


async def cancel(caller, job_ref):
    job_id = access.resolve(caller, job_ref, "job")
    db = get_database_registry().get_database(caller.profile_id)
    async with db.async_session_maker() as session:
        job = await session.get(McpOperation, job_id)
        if not job or job.deleted_at or job.client_id != caller.client_id:
            raise McpError("not_found", "Job is unavailable.")
        if job.state == "control_changed":
            raise McpError("control_changed", "The user took over this chat in Stimma; you can no longer drive it.")
        if job.state in ("succeeded", "failed", "cancelled", "interrupted"):
            return envelope(caller, job)
        _cancel(caller.profile_id, job_id, stop_turn=True)
        job.state = "cancelled"
        job.controller_version += 1
        await session.commit()
        return envelope(caller, job)


async def revoke(profile_id, client_id=None):
    access.lock(profile_id, client_id)
    db = get_database_registry().get_database(profile_id)
    async with db.async_session_maker() as session:
        query = select(McpOperation).where(
            McpOperation.state.in_(["queued", "running", "input_required"])
        )
        if client_id:
            query = query.where(McpOperation.client_id == client_id)
        for job in (await session.scalars(query)).all():
            _revoked.add((profile_id, job.client_id))
            _cancel(profile_id, job.id, stop_turn=True)
            job.state = "cancelled"
            job.controller_version += 1
        await session.commit()


async def takeover(profile_id, chat_id):
    """Desktop user input owns the chat from this point; stale MCP replies fail."""
    db = get_database_registry().get_database(profile_id)
    async with lock_for(profile_id):
        to_cancel = []
        async with db.async_session_maker() as session:
            rows = await session.scalars(
                select(McpOperation).where(
                    McpOperation.chat_id == chat_id,
                    McpOperation.operation.in_(
                        ["agent_start", "tools_run"]
                    ),
                )
            )
            for job in rows:
                job.controller_version += 1
                job.state = "control_changed"
                task = _tasks.get((profile_id, job.id))
                if task:
                    to_cancel.append(task)
            await session.commit()
        for task in to_cancel:
            task.cancel()


async def watch_revocations():
    """PIN/config changes revoke parked work as well as future dispatches."""
    while True:
        await asyncio.sleep(1)
        for key, caller in list(_callers.items()):
            try:
                _, _, stamp = access.stamp(caller.profile_id)
                if stamp == caller.stamp:
                    continue
            except (McpError, KeyError, ValueError):
                pass
            try:
                await revoke(caller.profile_id, caller.client_id)
            except (McpError, KeyError, ValueError):
                _cancel(*key, stop_turn=True)
            _callers.pop(key, None)


async def retry(caller, job_ref, key):
    db = get_database_registry().get_database(caller.profile_id)
    async with db.async_session_maker() as session:
        old = await session.get(McpOperation, access.resolve(caller, job_ref, "job"))
        if not old or old.deleted_at or old.client_id != caller.client_id or old.operation != "tools_run" or old.state != "failed":
            raise McpError(
                "retry_unavailable",
                "Only known failed tool items can be retried. Unknown outcomes need review.",
            )
        args = json.loads(old.input_json)
        if args.get("chain"):
            raise McpError(
                "retry_unavailable",
                "Inspect the retained chain outputs and start the failed step explicitly.",
            )
        items = json.loads(old.result_json or "{}").get("items", [])
        failed = [i["index"] for i in items if i.get("state") == "failed"]
        if not failed:
            raise McpError(
                "retry_unavailable",
                "There are no confirmed failed dispatches to retry.",
            )
        batches = args.get("batch") or [args["parameters"]]
        args["batch"] = [batches[i] for i in failed]
        args.pop("parameters", None)
        if "batch_labels" in args:
            args["batch_labels"] = [args["batch_labels"][i] for i in failed]
        indices = args.get("_batch_indices", list(range(len(batches))))
        args["_batch_indices"] = [indices[i] for i in failed]
        args["_retry_of"] = job_ref
    return await accept(caller, "tools_run", key, args)
