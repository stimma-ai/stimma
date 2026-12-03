"""V2 agent service — agentic loop with iterative tool calling."""

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from llm import FinishReason, llm_completion, QuotaExceededError, ContentFilteredError, Usage, classify_provider_http_error, is_auto_tool_choice_unsupported_error, strip_thinking_tags
from llm_correlation import llm_correlation_context
from llm_resolver import get_effective_llm_config, get_chat_llm_config, resolve_chat_effort, resolve_chat_model_slug, LLMNotConfiguredError, LLMInsufficientBalanceError, LLMUnavailableError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from core.logging import get_logger
from utils.workspace_copy import copy_workspace_file
from database import Chat, ChatItem, MediaItem
from utils.websocket import WebSocketManager

from .conversation import build_messages, max_output_tokens
from .agent_config import resolve_agent_config
from .llm_options import agent_llm_options
from ..hitl import HumanActionRequired
from .permissions import get_permission_decision, check_permission_for_call, check_stp_permission, apply_permission, apply_stp_permission, can_allow_whole_provider
from .prompts import get_system_prompt
from .tools.bash import get_shell_runtime_name
from .tools_registry import get_tools_schema, get_tool, get_all_tools, tool_arguments_error
from .tools.notepad import format_notepad_for_prompt
from .workspace import get_project_workspace, get_workspace_dir

log = get_logger(__name__)

# Track active executions to prevent concurrent runs on the same chat
_active_chat_executions: set[tuple[str, int]] = set()
_active_chat_tasks: dict[tuple[str, int], asyncio.Task] = {}
_interrupt_flags: dict[tuple[str, int], bool] = {}
# Messages the user sent to steer a running turn, waiting for the loop's next
# safe point. Only valid while that run is active: they are dropped when it
# ends, and the client (which still holds them in its queue) sends any
# undelivered ones as ordinary messages.
_pending_steers: dict[tuple[str, int], list[dict]] = {}
# Background-task notifications that arrived while a run was active, waiting
# for the same safe point as steers. Unlike steers they belong to the server:
# whatever is left when the run ends is persisted then (see run_agent).
_pending_notifications: dict[tuple[str, int], list[dict]] = {}


def _chat_key(chat_id: int) -> tuple[str, int]:
    from core.profile_context import get_current_profile
    return get_current_profile(), chat_id

def is_execution_active(chat_id: int) -> bool:
    """Check if there's an active agent execution for this chat."""
    return _chat_key(chat_id) in _active_chat_executions


def get_active_chat_ids() -> list[int]:
    """Return chat ids with an active agent execution."""
    from core.profile_context import get_current_profile
    profile_id = get_current_profile()
    return sorted(chat_id for profile, chat_id in _active_chat_executions if profile == profile_id)


async def claim_chat_task(chat_id: int) -> None:
    """Wait for any other run of this chat, then register the current task as it.

    Nothing awaits between the last check and the claim, so a run that starts
    afterwards (see _run_agent_background) waits for this one.
    """
    current = asyncio.current_task()
    while True:
        prev = get_active_task(chat_id)
        if not prev or prev.done() or prev is current:
            break
        await asyncio.gather(prev, return_exceptions=True)
    if current:
        _active_chat_tasks[_chat_key(chat_id)] = current


def get_active_task(chat_id: int) -> Optional[asyncio.Task]:
    """Return the asyncio task of the active execution for this chat, if any."""
    return _active_chat_tasks.get(_chat_key(chat_id))


def _mark_running(chat_id: int) -> None:
    _interrupt_flags[_chat_key(chat_id)] = False


def _mark_interrupted(chat_id: int) -> None:
    _interrupt_flags[_chat_key(chat_id)] = True


def _clear_interrupt(chat_id: int) -> None:
    _interrupt_flags.pop(_chat_key(chat_id), None)


def _is_interrupted(chat_id: int) -> bool:
    return bool(_interrupt_flags.get(_chat_key(chat_id)))


def add_steer(chat_id: int, steer: dict) -> bool:
    """Queue a steer for the active run. Returns False when nothing is running.

    steer: {steer_id, message_text, item_metadata (dict), selected_media_ids}.
    """
    if not is_execution_active(chat_id):
        return False
    pending = _pending_steers.setdefault(_chat_key(chat_id), [])
    # The client re-posts a steer it believes the server dropped; a retry
    # racing the original must not deliver the message twice.
    if not any(p.get("steer_id") == steer.get("steer_id") for p in pending):
        # The note on what the user did to media ends when they sent this.
        pending.append({**steer, "accepted_at": datetime.utcnow()})
    return True


def _has_pending_steers(chat_id: int) -> bool:
    return bool(_pending_steers.get(_chat_key(chat_id)))


def _drop_pending_steers(chat_id: int) -> None:
    _pending_steers.pop(_chat_key(chat_id), None)


STEER_REMINDER = (
    "<system-reminder>\n"
    "The user sent the message above while you were working. Take it into account "
    "and carry on with the task; don't redo finished work unless they ask.\n"
    "</system-reminder>"
)


async def _deliver_steers(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> bool:
    """Persist pending steers as user messages. Returns True if any were delivered.

    Only called between loop turns, when every tool result of the previous
    batch is already persisted — so a steer can never land between a tool call
    and its result.
    """
    steers = _pending_steers.pop(_chat_key(chat.id), None)
    if not steers:
        return False
    for steer in steers:
        metadata = dict(steer.get("item_metadata") or {})
        metadata["steer_id"] = steer.get("steer_id")
        media_ids = steer.get("selected_media_ids") or []
        if media_ids:
            copied = await _copy_media_to_workspace(media_ids, chat.id, session, chat.project_id)
            if copied:
                metadata["workspace_files"] = copied
        from media_actions import WINDOW_END_KEY, note_for_next_message
        until = steer.get("accepted_at") or datetime.utcnow()
        note = await note_for_next_message(session, chat.id, chat.created_at, until)
        if note:
            metadata["media_actions"] = note
        # Delivered later than sent: the next message's window starts here.
        metadata[WINDOW_END_KEY] = until.isoformat()
        item = ChatItem(
            chat_id=chat.id,
            item_type="user_message",
            message_text=steer.get("message_text"),
            item_metadata=json.dumps(metadata),
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat.id,
            "item": item.to_dict(),
        })
    return True


async def _persist_notification(chat_id: int, note: dict, session: AsyncSession, ws_manager) -> ChatItem:
    item = ChatItem(
        chat_id=chat_id,
        item_type="user_message",
        message_text=note["text"],
        item_metadata=json.dumps(note.get("metadata") or {"background_task": note["task"]}),
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    if ws_manager is not None:
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item.to_dict()})
    return item


async def _deliver_notifications(chat_id: int, session: AsyncSession, ws_manager) -> bool:
    notes = _pending_notifications.pop(_chat_key(chat_id), None)
    if not notes:
        return False
    for note in notes:
        await _persist_notification(chat_id, note, session, ws_manager)
    return True


async def _reserve_background_ids(chat_id: int, session: AsyncSession) -> dict[str, str]:
    """Background tasks the chat history says were started: {id: label}.

    Also keeps new task ids past these, even after a restart, so a new bg-1
    can't be taken for the one the agent already knows about.
    """
    from . import background as bg
    claims = (await session.execute(
        select(ChatItem.tool_result).where(
            ChatItem.chat_id == chat_id,
            ChatItem.item_type == "tool_result",
            ChatItem.tool_result.like("%in the background as task bg-%"),
        ).order_by(ChatItem.id)
    )).scalars().all()
    started: dict[str, str] = {}
    highest = 0
    for text in claims:
        for m in bg.DETACHED_CLAIM_RE.finditer(text or ""):
            started.setdefault(m.group(1), m.group(3) or "")
            highest = max(highest, int(m.group(2)))
    bg.reserve_ids_through(chat_id, highest)
    return started


async def _settle_lost_background_runs(chat_id: int, session: AsyncSession, ws_manager) -> bool:
    """Tell the agent about background tasks a server restart killed.

    A detached run_code lives only in this process. Its tool result told the
    agent it's still running and a notification will follow; after a restart
    neither is true, and the agent would wait for it forever. Any task the
    history calls running, that has no notification and wasn't started by this
    process, gets an "interrupted" notification now. Returns True if any did.
    """
    from . import background as bg
    started = await _reserve_background_ids(chat_id, session)
    if not started:
        return False
    notified = set()
    for meta in (await session.execute(
        select(ChatItem.item_metadata).where(
            ChatItem.chat_id == chat_id,
            ChatItem.item_type == "user_message",
            ChatItem.item_metadata.like('%"background_task"%'),
        )
    )).scalars().all():
        try:
            task = json.loads(meta or "{}").get("background_task") or {}
        except (ValueError, TypeError, AttributeError):
            continue
        if task.get("id"):
            notified.add(task["id"])
    lost = [
        (run_id, label) for run_id, label in started.items()
        if run_id not in notified and not bg.started_here(chat_id, run_id)
    ]
    for run_id, label in lost:
        log.info(f"Chat {chat_id}: background task {run_id} was lost to a server restart")
        await _persist_notification(chat_id, {
            "text": bg.lost_notification_text(run_id, label),
            "task": {"id": run_id, "label": label, "state": "interrupted"},
        }, session, ws_manager)
    return bool(lost)


async def deliver_background_notification(chat_id: int, note: dict, ws_manager, *, wake: bool) -> None:
    """Hand a finished background task's receipt to the agent that owns it.

    note: {text, task: {id, label, state}}. A running turn takes it at its next
    step, like a steer. An idle chat gets it persisted now and, with ``wake``,
    a new turn so the agent can act on it.
    """
    if is_execution_active(chat_id):
        _pending_notifications.setdefault(_chat_key(chat_id), []).append({**note, "wake": wake})
        return
    await _flush_notifications(chat_id, [{**note, "wake": wake}], ws_manager, allow_wake=True)


async def _flush_notifications(chat_id: int, notes: list[dict], ws_manager, *, allow_wake: bool) -> None:
    from core.profile_context import get_current_profile
    from database_registry import get_database_registry
    profile_id = get_current_profile()
    db = get_database_registry().get_database(profile_id)
    last_id = None
    async with db.async_session_maker() as session:
        for note in notes:
            last_id = (await _persist_notification(chat_id, note, session, ws_manager)).id
    if allow_wake and last_id is not None and any(n.get("wake") for n in notes):
        await _wake_for_notification(chat_id, last_id, profile_id)


async def _wake_for_notification(chat_id: int, notification_id: int, profile_id: str) -> None:
    """Start a turn for a notification nobody has answered yet."""
    from core.profile_context import ProfileScope

    with ProfileScope(profile_id):
        prev = get_active_task(chat_id)
        if prev and not prev.done() and prev is not asyncio.current_task():
            await asyncio.gather(prev, return_exceptions=True)
        from database_registry import get_database_registry
        db = get_database_registry().get_database(profile_id)
        async with db.async_session_maker() as session:
            later = (await session.execute(
                select(ChatItem.id).where(
                    ChatItem.chat_id == chat_id,
                    ChatItem.id > notification_id,
                    ChatItem.item_type.in_(("assistant_message", "tool_call", "user_message")),
                ).limit(1)
            )).scalar_one_or_none()
            chat = await session.get(Chat, chat_id)
            settings = {}
            if chat is not None and chat.generation_settings:
                try:
                    settings = json.loads(chat.generation_settings)
                except (json.JSONDecodeError, TypeError):
                    settings = {}
        if later is not None or is_execution_active(chat_id) or chat is None:
            return  # a turn since then has seen it
        if "_v2_pending" in settings or "_v2_ask_pending" in settings:
            return  # waiting on the user; the receipt is in history for when they answer
        from routes.chats import _run_agent_background
        await _run_agent_background(chat_id, None, profile_id)


async def _on_background_finished(run, output: str) -> None:
    from .background import notification_text
    from utils.websocket import ws_manager as global_ws
    note = {
        "text": notification_text(run, output),
        "task": {"id": run.id, "label": run.label, "state": run.state},
    }
    await deliver_background_notification(run.chat_id, note, run.ws_manager or global_ws, wake=run.wake)


# Chats the agent asked to move into another project during their own turn:
# {chat key: project id}. A running turn holds its workspace path (tool calls,
# code sandboxes, shells), so the move waits until the turn ends.
_pending_chat_moves: dict[tuple[str, int], int] = {}


def request_chat_move(chat_id: int, project_id: Optional[int]) -> None:
    """Move this chat into ``project_id`` when its current turn ends.

    ``None`` cancels a move asked for earlier in the turn.
    """
    if project_id is None:
        _pending_chat_moves.pop(_chat_key(chat_id), None)
    else:
        _pending_chat_moves[_chat_key(chat_id)] = project_id


def pending_chat_move(chat_id: int) -> Optional[int]:
    return _pending_chat_moves.get(_chat_key(chat_id))


async def apply_pending_chat_move(chat_id: int, ws_manager) -> bool:
    """Carry out a move the agent asked for this turn. Returns True if it moved.

    Runs on a session of its own, so it works however the turn ended.
    """
    project_id = _pending_chat_moves.get(_chat_key(chat_id))
    if project_id is None:
        return False
    from . import background as bg
    if bg.list_runs(chat_id, include_finished=False):
        # Work the agent left running still writes to the current workspace.
        log.warning(f"Chat {chat_id}: not moving to project {project_id} while background work runs")
        return False
    from core.profile_context import get_current_profile
    from database_registry import get_database_registry
    from project_service import is_live_project
    from routes.chats import _commit_with_workspace_moves

    db = get_database_registry().get_database(get_current_profile())
    async with db.async_session_maker() as session:
        chat = await session.get(Chat, chat_id)
        if chat is not None and chat.deleted_at is None and _turn_paused(chat):
            # Waiting on a permission or a question: the turn resumes with the
            # calls it already planned, so the move waits for its real end.
            return False
        _pending_chat_moves.pop(_chat_key(chat_id), None)
        if (
            chat is None
            or chat.deleted_at is not None
            or chat.project_id == project_id
            or not await is_live_project(session, project_id)
        ):
            return False
        previous_project_id = chat.project_id
        chat.project_id = project_id
        await _commit_with_workspace_moves(session, [(chat.id, previous_project_id, project_id)])
        await session.refresh(chat)
        if ws_manager is not None:
            await ws_manager.broadcast("chat_updated", {
                "chat_id": chat.id,
                "project_id": chat.project_id,
                "chat": chat.to_dict(),
                "settings_changed": False,
            })
    return True


def _turn_paused(chat: Chat) -> bool:
    """The turn stopped for a permission prompt or ask_user and will resume."""
    try:
        settings = json.loads(chat.generation_settings or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(settings, dict) and ("_v2_pending" in settings or "_v2_ask_pending" in settings)


async def _finish_execution(chat_id: int, ws_manager) -> None:
    """End a run: apply any move it asked for, then release the chat."""
    try:
        await apply_pending_chat_move(chat_id, ws_manager)
    except Exception as e:  # noqa: BLE001 - the run must still end
        log.error(f"Chat {chat_id}: moving to its new project failed: {type(e).__name__}: {e}")
    finally:
        _end_execution(chat_id, ws_manager)


def _end_execution(chat_id: int, ws_manager) -> None:
    """Bookkeeping when a run ends, however it ends."""
    _active_chat_executions.discard(_chat_key(chat_id))
    _active_chat_tasks.pop(_chat_key(chat_id), None)
    _drop_pending_steers(chat_id)
    stopped = _is_interrupted(chat_id)
    _clear_interrupt(chat_id)
    # Background receipts that arrived too late for this run still reach the
    # chat; they start a turn of their own unless the user stopped this one.
    leftover = _pending_notifications.pop(_chat_key(chat_id), None)
    if leftover:
        asyncio.create_task(_flush_notifications(chat_id, leftover, ws_manager, allow_wake=not stopped))


def _max_turns_for_chat(chat: Chat) -> int:
    # A pure backstop for a run nobody is watching, on a key with no spend limit
    # of its own. Stimma Cloud quota and the user's stop button end a run sooner,
    # and the repeated-call check catches the common way of getting stuck, so
    # legitimate long work should never reach it. Exhausting it is handled
    # gracefully (see the for/else in the loop).
    return 1000


# A model repeating a call whose result it already has is either stuck or about
# to be. It may be deliberate (a retry, or another take on a generation), so warn
# first and leave room to recover before pausing.
_REPEATED_CALL_NUDGE_AT = 5
_REPEATED_CALL_STOP_AT = 15


def _tool_batch_signature(tool_calls: list) -> list[tuple[str, str]]:
    """Identify a turn's tool calls, ignoring argument and parallel call order."""
    signature = []
    for tool_call in tool_calls:
        try:
            arguments = json.dumps(json.loads(tool_call.arguments or "{}"), sort_keys=True)
        except (json.JSONDecodeError, TypeError):
            arguments = tool_call.arguments or ""
        signature.append((tool_call.name, arguments))
    return sorted(signature)


def _track_skill_invoked(chat_id: int, skill_name: str) -> None:
    """Emit stimpack_invoked {chatHash, stimpackSource, stimpackName?}.

    The invoked unit is a skill; source/name classification runs on its owning
    pack. The name passes only for marketplace packs (catalog data, D17) — dev /
    user-authored skill names are user content and never egress.
    """
    try:
        from object_hash import salted_hash
        from telemetry import get_telemetry_client
        from .stimpacks import find_skill, telemetry_stimpack_source
        found = find_skill(skill_name)
        source = telemetry_stimpack_source(found[0] if found else None)
        props = {
            "chatHash": salted_hash(f"chat:{chat_id}"),
            "stimpackSource": source,
        }
        if source == "marketplace":
            props["stimpackName"] = skill_name
        get_telemetry_client().track("stimpack_invoked", props, category="chat")
    except Exception:
        pass


def _format_raw_error(e: BaseException) -> str:
    """Build the raw-error text shown behind the chat error 'Details' disclosure.

    Stitches together: `ClassName: str(e)` on the first line, then any upstream
    provider detail the exception carries (cloud-routed errors propagate
    `upstream_message` / `upstream_metadata` / `upstream_status` through
    QuotaExceededError and ContentFilteredError so users can troubleshoot
    without devmode). LLMProviderHTTPError carries bounded, sanitized provider
    diagnostics in the same fields. Other exceptions use `str(e)` alone.
    """
    parts: list[str] = [f"{type(e).__name__}: {e}"]
    upstream_status = getattr(e, "upstream_status", None)
    upstream_message = getattr(e, "upstream_message", None)
    upstream_metadata = getattr(e, "upstream_metadata", None)
    if upstream_status is not None:
        parts.append(f"\nUpstream status: {upstream_status}")
    if upstream_message:
        parts.append(f"\nUpstream message:\n{upstream_message}")
    if upstream_metadata:
        try:
            meta_str = json.dumps(upstream_metadata, indent=2, default=str)
        except Exception:
            meta_str = str(upstream_metadata)
        parts.append(f"\nUpstream metadata:\n{meta_str}")
    return "".join(parts)


class _AgentInterrupted(Exception):
    """Internal signal that the current v2 run was interrupted by the user."""


def _raise_if_interrupted(chat_id: int) -> None:
    from mcp_server.jobs import check_execution
    check_execution()
    if _is_interrupted(chat_id):
        raise _AgentInterrupted()


async def _create_thinking_item(
    chat_id: int,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> ChatItem:
    item = ChatItem(
        chat_id=chat_id,
        item_type="assistant_message",
        message_text="",
        item_metadata=json.dumps({"thinking_status": "in_progress"}),
    )
    session.add(item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": item.to_dict(),
    })
    return item


async def _finalize_thinking_item(
    item: ChatItem,
    message_text: str,
    reasoning: str | None,
    duration_seconds: float,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    usage: Usage | None = None,
    model: str = "",
    elapsed_seconds: float = 0.0,
    tokens_per_second: float = 0.0,
    estimated_prompt_tokens: int = 0,
    context_tokens: int = 0,
) -> None:
    item.message_text = message_text
    metadata = {
        "thinking_status": "completed",
        "thinking_content": reasoning or "",
        "thinking_duration_seconds": round(duration_seconds, 2),
        # The row was created when the call started; this is when the reply landed.
        "finished_at": datetime.utcnow().isoformat(),
    }
    metadata["llm_call_size"] = {
        "context_tokens": int(context_tokens),
        "estimated_prompt_tokens": int(estimated_prompt_tokens),
    }
    if usage:
        metadata["llm_usage"] = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "model": model,
            "elapsed_seconds": round(elapsed_seconds, 2),
            "tokens_per_second": round(tokens_per_second, 1),
            "estimated_prompt_tokens": int(estimated_prompt_tokens),
            "context_tokens": int(context_tokens),
        }
    item.item_metadata = json.dumps(metadata)
    await session.commit()
    await ws_manager.broadcast("chat_item_updated", {
        "chat_id": item.chat_id,
        "item": item.to_dict(),
    })


async def _fail_thinking_item(
    item: ChatItem,
    error_text: str,
    duration_seconds: float,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    usage: Usage | None = None,
    model: str = "",
    elapsed_seconds: float = 0.0,
    tokens_per_second: float = 0.0,
    estimated_prompt_tokens: int = 0,
) -> None:
    metadata = {
        "thinking_status": "failed",
        "thinking_content": error_text,
        "thinking_duration_seconds": round(duration_seconds, 2),
    }
    if usage:
        metadata["llm_usage"] = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "model": model,
            "elapsed_seconds": round(elapsed_seconds, 2),
            "tokens_per_second": round(tokens_per_second, 1),
            "estimated_prompt_tokens": int(estimated_prompt_tokens),
        }
    item.item_metadata = json.dumps(metadata)
    await session.commit()
    await ws_manager.broadcast("chat_item_updated", {
        "chat_id": item.chat_id,
        "item": item.to_dict(),
    })


async def _interrupt_in_progress_thinking_items(
    chat_id: int,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> None:
    result = await session.execute(
        select(ChatItem)
        .where(ChatItem.chat_id == chat_id)
        .where(ChatItem.item_type == "assistant_message")
    )
    interrupted_items: list[ChatItem] = []
    for item in result.scalars().all():
        try:
            metadata = json.loads(item.item_metadata) if item.item_metadata else {}
        except (json.JSONDecodeError, TypeError):
            metadata = {}
        if metadata.get("thinking_status") != "in_progress":
            continue
        item.item_metadata = json.dumps({
            "thinking_status": "failed",
            "thinking_content": "Interrupted by user.",
            "thinking_duration_seconds": 0,
        })
        interrupted_items.append(item)

    if not interrupted_items:
        return

    await session.commit()
    for item in interrupted_items:
        await session.refresh(item)
        await ws_manager.broadcast("chat_item_updated", {
            "chat_id": chat_id,
            "item": item.to_dict(),
        })


def _enrich_tool_args(fn_name: str, fn_arguments: str) -> str:
    """Add display metadata (prefixed with _) to tool_args for frontend display."""
    try:
        args = json.loads(fn_arguments) if fn_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return fn_arguments
    if not isinstance(args, dict):
        return fn_arguments

    if fn_name == "skill" and args.get("name"):
        from .stimpacks import load_skill
        loaded = load_skill(args["name"])
        if loaded and loaded.skill.display_name:
            args["_display_name"] = loaded.skill.display_name

    if fn_name == "call_tool" and args.get("tool_id"):
        from .tools.discover import get_tool_display_name
        display = get_tool_display_name(args["tool_id"])
        if display:
            args["_display_name"] = display

    if fn_name == "run_code" and isinstance(args.get("label"), str):
        label = args["label"].strip()
        if label:
            args["_display_name"] = label

    if args.get("_display_name"):
        return json.dumps(args)
    return fn_arguments


def _parse_tool_args(raw_arguments: Optional[str]) -> dict:
    try:
        parsed = json.loads(raw_arguments) if raw_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dump_tool_args(arguments: dict) -> str:
    return json.dumps(arguments)


def _provider_state_metadata(
    provider_state: dict | None,
    call_size: dict | None = None,
) -> str | None:
    """Serialize opaque native-provider continuation state for a tool item.

    call_size records how big this LLM call really was against our estimate. A
    tool-only turn has no other item to carry it.
    """
    metadata = {}
    if provider_state:
        metadata["llm_provider_state"] = provider_state
    if call_size:
        metadata["llm_call_size"] = call_size
    return json.dumps(metadata) if metadata else None


def _serialize_tool_result(fn_name: str, result_str: str) -> str:
    if isinstance(result_str, str) and result_str.startswith("Error"):
        return json.dumps({
            "tool_name": fn_name,
            "error": result_str,
            "error_summary": result_str,
        })
    return result_str


def _annotate_ask_sequence(
    current_args: dict,
    remaining_tool_calls: list[dict],
) -> tuple[dict, list[dict]]:
    """Add progress metadata when multiple ask_user calls occur back-to-back."""
    ask_sequence = [current_args]
    consecutive_count = 0

    for tc in remaining_tool_calls:
        if tc.get("fn_name") != "ask_user":
            break
        ask_sequence.append(_parse_tool_args(tc.get("fn_arguments")))
        consecutive_count += 1

    if len(ask_sequence) <= 1:
        return current_args, remaining_tool_calls

    question_plan = [
        str(args.get("question") or f"Question {idx}")
        for idx, args in enumerate(ask_sequence, start=1)
    ]
    total = len(ask_sequence)

    def annotate(args: dict, index: int) -> dict:
        enriched = dict(args)
        enriched.setdefault("question_index", index)
        enriched.setdefault("question_total", total)
        enriched.setdefault("question_plan", question_plan)
        return enriched

    updated_remaining = list(remaining_tool_calls)
    for offset in range(consecutive_count):
        updated = dict(updated_remaining[offset])
        updated["fn_arguments"] = _dump_tool_args(annotate(ask_sequence[offset + 1], offset + 2))
        updated_remaining[offset] = updated

    return annotate(current_args, 1), updated_remaining


async def _existing_media_ids(session: AsyncSession, media_ids: set[int]) -> set[int]:
    if not media_ids:
        return set()
    from database import MediaItem
    result = await session.execute(select(MediaItem.id).where(MediaItem.id.in_(media_ids)))
    return set(result.scalars().all())


async def _resolve_ask_option_media(
    options: Optional[list],
    workspace_dir: str | None,
    session: AsyncSession,
    chat_id: int,
    project_workspace_dir: str | None = None,
) -> Optional[list]:
    """Give ask_user options a library `media_id` the UI can render.

    `path` is saved to the library. A `media_id` that doesn't exist is dropped
    (falling back to `path` when one is given) so the card never shows a blank tile.
    """
    if not options:
        return options
    from .tools.show import _auto_save_path

    claimed = {
        opt["media_id"] for opt in options
        if isinstance(opt, dict) and isinstance(opt.get("media_id"), int)
    }
    known = await _existing_media_ids(session, claimed)

    resolved = []
    for opt in options:
        if isinstance(opt, dict) and opt.get("media_id") is not None and opt.get("media_id") not in known:
            log.warning(
                f"[ask_user] Option {opt.get('label')!r} references unknown media_id "
                f"{opt.get('media_id')!r}" + ("; using its path instead" if opt.get("path") else "; dropping it")
            )
            opt = {k: v for k, v in opt.items() if k != "media_id"}
        if isinstance(opt, dict) and opt.get("path") and opt.get("media_id") is None:
            media_id = await _auto_save_path(
                str(opt["path"]), workspace_dir, session, chat_id,
                project_workspace_dir=project_workspace_dir,
            )
            opt = {k: v for k, v in opt.items() if k != "path"}
            if media_id is not None:
                opt["media_id"] = media_id
        resolved.append(opt)
    return resolved


async def _pause_for_ask_user(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    tool_call_id: str,
    turn: int,
    question_args: dict,
    remaining_tool_calls: Optional[list] = None,
    workspace_dir: str | None = None,
    project_workspace_dir: str | None = None,
) -> None:
    """Pause execution and create a HITL request for ask_user."""
    from ..hitl import HumanActionRequest

    question = question_args.get("question", "")
    ask_options = await _resolve_ask_option_media(
        question_args.get("options"), workspace_dir, session, chat.id,
        project_workspace_dir,
    )
    ask_questions = question_args.get("questions")
    if ask_questions:
        ask_questions = [
            {**q, "options": await _resolve_ask_option_media(
                q.get("options"), workspace_dir, session, chat.id,
                project_workspace_dir,
            )} if isinstance(q, dict) else q
            for q in ask_questions
        ]

    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = {
        "tool_call_id": tool_call_id,
        "turn": turn,
        "remaining_tool_calls": remaining_tool_calls or [],
    }
    gen_settings["_v2_ask_pending"] = pending
    chat.generation_settings = json.dumps(gen_settings)

    hitl_action = HumanActionRequest(
        type="ask_user",
        prompt=question,
        ask_options=ask_options,
        ask_questions=ask_questions,
        ask_question_index=question_args.get("question_index"),
        ask_question_total=question_args.get("question_total"),
        ask_question_plan=question_args.get("question_plan"),
        node_id=tool_call_id,
        tool_call_id=tool_call_id,
    )
    hitl_item = ChatItem(
        chat_id=chat.id,
        item_type="hitl_request",
        item_metadata=json.dumps(hitl_action.to_dict()),
    )
    session.add(hitl_item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat.id,
        "item": hitl_item.to_dict(),
    })


async def _execute_tool_call(
    fn_name: str,
    fn_arguments: str,
    tool_call_id: str,
    chat_id: int,
    workspace_dir: str,
    project_workspace_dir: str | None,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    chat: Optional[Chat] = None,
    call_item_id: Optional[int] = None,
    shown_media_ids: set[int] | None = None,
    enabled_stimpacks: list[str] | None = None,
    parent_turn: int = 0,
    parent_remaining: list | None = None,
    effective_model_slug: str | None = None,
    needs_continuation_out: list[bool] | None = None,
    native_shell_approved: bool = False,
) -> str:
    """Execute a single tool call and save the result ChatItem. Returns result string.

    ``needs_continuation_out``, if provided, is a mutable list the tool can
    append ``True`` to when its result represents unresolved work the agent
    must act on (not just narrate). The loop uses this to detect stalls.
    """
    _raise_if_interrupted(chat_id)
    tool_llm_usage = None
    injected_messages: list[dict] = []
    after_result_saved: list = []
    # Dispatch is scope-aware: a flow chat must never execute an agent-only
    # tool even if one somehow made it into the model's tool_calls (stale
    # schema from a prior turn, hallucination, etc.). Returns None → falls
    # through to the "unknown tool" error path below.
    scope = "flow" if (chat is not None and chat.flow_id is not None) else "agent"
    tool = get_tool(fn_name, scope=scope)
    if tool:
        try:
            kwargs = json.loads(fn_arguments) if fn_arguments else {}
            kwargs["_tool_scope"] = scope
            if shown_media_ids is not None:
                kwargs["_shown_media_ids"] = shown_media_ids
            # Pass model slug to all tools that may call the LLM
            kwargs["_effective_model_slug"] = effective_model_slug
            # Pass parent item id, ws_manager, and loop context for delegate subagent
            if fn_name == "delegate" and call_item_id is not None:
                kwargs["_parent_item_id"] = call_item_id
                kwargs["_ws_manager"] = ws_manager
                kwargs["_parent_turn"] = parent_turn
                kwargs["_parent_remaining"] = parent_remaining or []
            # run_code can move to the background: it needs to know when the user
            # is waiting to be heard, and how to report back once it finishes.
            if fn_name in ("run_code", "run_file"):
                kwargs["_ws_manager"] = ws_manager
                kwargs["_has_pending_input"] = lambda: _has_pending_steers(chat_id)
                kwargs["_on_background_finished"] = _on_background_finished
                kwargs["_after_result_saved"] = after_result_saved
            # Pass enabled stimpacks so run_code can resolve stimpack lib modules
            if enabled_stimpacks:
                kwargs["_enabled_stimpacks"] = enabled_stimpacks
            # Mutable containers for tools to stash data back to us
            usage_out = {}
            kwargs["_llm_usage_out"] = usage_out
            kwargs["_injected_messages"] = injected_messages
            if needs_continuation_out is not None:
                kwargs["_needs_continuation_out"] = needs_continuation_out
            handler = tool.handler
            if fn_name == "bash" and chat is not None and not native_shell_approved:
                from .workspace_commands import parse_workspace_command, run_workspace_command
                if (await get_permission_decision("bash", chat, session) == "ask"
                        and parse_workspace_command(str(kwargs.get("command", ""))) is not None):
                    # Revalidate and execute through workspace capabilities. A
                    # failed validation must never fall through to a real shell.
                    handler = run_workspace_command
            result_str = await handler(
                session=session,
                chat_id=chat_id,
                workspace_dir=workspace_dir,
                project_workspace_dir=project_workspace_dir,
                project_id=chat.project_id if chat else None,
                interrupt_checker=lambda: _is_interrupted(chat_id),
                **kwargs,
            )
            # Pick up LLM usage from run_code (stashed on the mutable container)
            tool_llm_usage = usage_out.get("llm_usage")
            _raise_if_interrupted(chat_id)
        except (_AgentInterrupted, asyncio.CancelledError):
            raise
        except HumanActionRequired:
            raise
        except Exception as e:
            log.error(f"Tool {fn_name} error: {e}")
            result_str = f"Error: {e}"
    else:
        result_str = f"Error: Unknown tool '{fn_name}'"

    _raise_if_interrupted(chat_id)

    # Build tool_result metadata
    result_metadata_dict = {}
    if fn_name == "delegate" and call_item_id is not None:
        # Store subagent trace info for the debug modal
        try:
            delegate_args = json.loads(fn_arguments) if fn_arguments else {}
        except (json.JSONDecodeError, TypeError):
            delegate_args = {}
        result_metadata_dict["subagent_trace"] = {
            "task": delegate_args.get("task", ""),
            "specialist": delegate_args.get("specialist"),
            "context": delegate_args.get("context"),
            "parent_item_id": call_item_id,
        }
    if tool_llm_usage:
        result_metadata_dict["llm_usage"] = tool_llm_usage

    result_item = ChatItem(
        chat_id=chat_id,
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result=_serialize_tool_result(fn_name, result_str),
        item_metadata=json.dumps(result_metadata_dict) if result_metadata_dict else None,
    )
    session.add(result_item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": result_item.to_dict(),
    })
    for hook in after_result_saved:
        hook()

    # Inject skill content as conversation messages (from skill tool invoke).
    # The item_type stays "stimpack_injection" so existing history renders.
    if injected_messages:
        for inj in injected_messages:
            inj_item = ChatItem(
                chat_id=chat_id,
                item_type="stimpack_injection",
                message_text=inj["content"],
                item_metadata=json.dumps({
                    "skill_name": inj.get("skill_name", ""),
                    "skill_display_name": inj.get("skill_display_name", ""),
                }),
            )
            session.add(inj_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": inj_item.to_dict(),
            })

    # Broadcast run_code LLM usage so dev mode UI updates in real-time
    if tool_llm_usage and tool_llm_usage.get("calls", 0) > 0:
        tool_elapsed = tool_llm_usage.get("elapsed_seconds", 0.0)
        tool_comp = tool_llm_usage.get("completion_tokens", 0)
        await ws_manager.broadcast("llm_usage", {
            "chat_id": chat_id,
            "prompt_tokens": tool_llm_usage["prompt_tokens"],
            "completion_tokens": tool_comp,
            "total_tokens": tool_llm_usage["total_tokens"],
            "reasoning_tokens": tool_llm_usage["reasoning_tokens"],
            "tokens_per_second": round(tool_comp / tool_elapsed, 1) if tool_elapsed > 0 else 0,
            "cumulative_llm_seconds": round(tool_elapsed, 2),
            "source": "run_code",
        })

    return result_str


def _build_tool_prompt(fn_name: str, kwargs: dict) -> str:
    """Build a human-readable permission prompt for a tool call."""
    if fn_name == "bash":
        purpose = str(kwargs.get("purpose", "")).strip()
        if purpose:
            return purpose
        cmd = kwargs.get("command", "")
        return f"Run {get_shell_runtime_name()} command: {cmd}"
    elif fn_name == "run_code":
        code = str(kwargs.get("code", "")).strip()
        preview = code.splitlines()[0][:80] if code else ""
        return f"Run Python code: {preview}" if preview else "Run Python code"
    elif fn_name == "browse_web":
        action = kwargs.get("action", "")
        if action == "fetch":
            url = kwargs.get("url", "")
            return f"Fetch URL: {url}"
        query = kwargs.get("query", "")
        suffix = " (images)" if action == "search_images" else ""
        return f"Search the web{suffix}: {query}"
    elif fn_name == "call_tool":
        tool_id = kwargs.get("tool_id", "")
        inputs = kwargs.get("inputs", {})
        prompt = str(inputs.get("prompt", ""))[:80]
        return f"Generate with {tool_id}: {prompt}" if prompt else f"Generate with {tool_id}"
    return f"Use tool: {fn_name}"


def _execution_workspace_dir(chat: Chat) -> str | Path:
    """Where this chat's tool calls run: a flow chat edits its flow's directory."""
    if chat.flow_id is not None:
        from flow_runtime import get_flow_dir
        flow_dir = get_flow_dir(chat.flow_id)
        if flow_dir.exists():
            return str(flow_dir)
    return get_workspace_dir(chat.id, chat.project_id)


async def _needs_permission(
    fn_name: str,
    fn_arguments: str,
    chat: Chat,
    session: AsyncSession,
    workspace_dir: str | Path | None = None,
) -> bool:
    """Check if a tool call needs permission — handles both V2 gating and STP tool gating.

    workspace_dir is where the call will run; the bash preflight must check
    that directory, not a default one.
    """
    if fn_name == "bash" and await get_permission_decision("bash", chat, session) == "ask":
        from .workspace_commands import can_run_in_workspace
        args = _parse_tool_args(fn_arguments)
        if workspace_dir is None:
            workspace_dir = _execution_workspace_dir(chat)
        if can_run_in_workspace(str(args.get("command", "")), workspace_dir):
            return False
    # V2 tool-level gating (bash, browse_web, run_code)
    if not await check_permission_for_call(fn_name, fn_arguments, chat, session):
        return True

    # For call_tool, also check per-STP-tool-id permission
    if fn_name == "call_tool":
        try:
            args = json.loads(fn_arguments) if fn_arguments else {}
            stp_tool_id = args.get("tool_id", "")
            if stp_tool_id and not await check_stp_permission(stp_tool_id, chat, session):
                return True
        except (json.JSONDecodeError, TypeError):
            pass

    return False


async def _pause_for_permission(
    fn_name: str,
    fn_arguments: str,
    tool_call_id: str,
    remaining_tool_calls: list,
    turn: int,
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    llm_provider_state: dict | None = None,
) -> None:
    """Pause execution and create a HITL request for tool permission."""
    from ..hitl import HumanActionRequest, HumanActionRequired

    chat_id = chat.id
    kwargs = json.loads(fn_arguments) if fn_arguments else {}
    kwargs["_v2_tool_name"] = fn_name

    # Add tool display name for frontend when calling an STP tool
    if fn_name == "call_tool":
        tool_id = kwargs.get("tool_id", "")
        if tool_id:
            try:
                from providers.registry import ProviderRegistry
                from .tools.call_tool import _resolve_effective_task_type
                registry = ProviderRegistry()
                pt = registry.get_tool(tool_id)
                if pt:
                    provider, descriptor = pt
                    inputs = kwargs.get("inputs", {}) or {}
                    task_type = _resolve_effective_task_type(descriptor, inputs) if isinstance(inputs, dict) else None
                    kwargs = {
                        **kwargs,
                        "_display_name": descriptor.name,
                        "_provider_name": provider.provider_name,
                        "_provider_id": provider.provider_id,
                        "_provider_grantable": can_allow_whole_provider(provider.provider_id),
                        "_task_type": task_type,
                    }
            except Exception:
                pass

    # Build HITL action
    hitl_action = HumanActionRequest(
        type="v2_tool_permission",
        prompt=_build_tool_prompt(fn_name, kwargs),
        node_id=tool_call_id,
        tool_call_id=tool_call_id,
        v2_tool_args=kwargs,
    )

    # Save pending state so resume can continue the loop
    pending = {
        "tool_name": fn_name,
        "tool_call_id": tool_call_id,
        "fn_arguments": fn_arguments,
        "remaining_tool_calls": remaining_tool_calls,
        "turn": turn,
        "llm_provider_state": llm_provider_state,
    }
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass
    gen_settings["_v2_pending"] = pending
    chat.generation_settings = json.dumps(gen_settings)

    # Save HITL request ChatItem
    hitl_item = ChatItem(
        chat_id=chat_id,
        item_type="hitl_request",
        item_metadata=json.dumps(hitl_action.to_dict()),
    )
    session.add(hitl_item)
    await session.commit()

    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": hitl_item.to_dict(),
    })

    raise HumanActionRequired(hitl_action)


# Characters that survive a round trip through the model badly enough to break
# the file open that follows. macOS screenshot names carry U+202F (narrow no-break
# space) before AM/PM, and a model retyping that name emits a plain space — so the
# path it writes does not exist and the run dies on FileNotFoundError. Normalizing
# at copy time means the name the agent is told is the name on disk.
_UNICODE_SPACES = (
    "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u202f\u205f\u3000"
)
# Zero-width characters are invisible in the prompt and unreproducible by hand.
_ZERO_WIDTH = "\u200b\u200c\u200d\ufeff"


def _workspace_safe_filename(filename: str) -> str:
    """Fold exotic whitespace in a copied attachment's name down to ASCII."""
    cleaned = filename
    for ch in _UNICODE_SPACES:
        cleaned = cleaned.replace(ch, " ")
    for ch in _ZERO_WIDTH:
        cleaned = cleaned.replace(ch, "")
    return cleaned.strip() or filename


async def _copy_media_to_workspace(
    media_ids: List[int],
    chat_id: int,
    session: AsyncSession,
    project_id: int | None = None,
) -> List[Dict[str, Any]]:
    """Copy selected media files into the workspace.

    Returns list of dicts: [{"media_id": 123, "filename": "image.png",
    "generated_by": "provider:tool", "task_type": "image-to-image",
    "source_media_ids": [41]}, ...] — the provenance keys are present only
    when the item recorded them, and feed the attachment note so the agent
    starts from the real generating tool instead of guessing.
    """
    workspace = get_workspace_dir(chat_id, project_id)
    copied = []
    result = await session.execute(
        select(MediaItem).where(MediaItem.id.in_(media_ids))
    )
    for item in result.scalars().all():
        if item.file_format == "stimmaelement":
            # An element is opened as the agent edits it, not copied as a raw bundle.
            entry = await _checkout_attached_element(session, item, workspace)
            if entry:
                copied.append(entry)
            continue
        file_path = item.file_path
        if file_path and os.path.exists(file_path):
            filename = _workspace_safe_filename(os.path.basename(file_path))
            dest = os.path.join(str(workspace), filename)
            try:
                source_path = Path(file_path)
                if source_path.is_dir():
                    if os.path.exists(dest):
                        shutil.rmtree(dest)
                    shutil.copytree(file_path, dest, copy_function=copy_workspace_file)
                else:
                    copy_workspace_file(file_path, dest)
                entry: Dict[str, Any] = {"media_id": item.id, "filename": filename}
                gen = {}
                if item.generation_metadata:
                    try:
                        gen = json.loads(item.generation_metadata) or {}
                    except (ValueError, TypeError):
                        gen = {}
                tool_id = item.tool_id or gen.get("tool_id")
                if tool_id:
                    entry["generated_by"] = tool_id
                if gen.get("task_type"):
                    entry["task_type"] = gen["task_type"]
                source_ids = [
                    s["media_id"] for s in gen.get("source_inputs") or []
                    if isinstance(s, dict) and s.get("media_id")
                ]
                if source_ids:
                    entry["source_media_ids"] = source_ids
                copied.append(entry)
            except Exception as e:
                log.warning(f"Failed to copy media {item.id} to workspace: {e}")
    return copied


async def _checkout_attached_element(
    session: AsyncSession,
    item: MediaItem,
    workspace: Path,
) -> Dict[str, Any] | None:
    """Check an attached element out under elements/<slug>/ for the agent."""
    from database import AssetRevision
    from elements.bundle import ElementError
    from elements.workspace import open_element

    asset_id = await session.scalar(
        select(AssetRevision.asset_id).where(
            AssetRevision.primary_media_id == item.id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if asset_id is None:
        return None
    try:
        checkout = await open_element(session, workspace, int(asset_id))
    except ElementError as e:
        log.warning(f"Failed to open attached element {asset_id}: {e}")
        return None
    return {
        "media_id": item.id,
        "filename": f"{checkout.path}/",
        "element_asset_id": int(asset_id),
    }


async def _stamp_workspace_files_on_message(
    chat_id: int,
    workspace_files: List[Dict[str, Any]],
    session: AsyncSession,
) -> None:
    """Update the most recent user_message's metadata with workspace file info."""
    result = await session.execute(
        select(ChatItem)
        .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "user_message")
        .order_by(ChatItem.created_at.desc())
        .limit(1)
    )
    item = result.scalar_one_or_none()
    if not item:
        return

    metadata = {}
    if item.item_metadata:
        try:
            metadata = json.loads(item.item_metadata) if isinstance(item.item_metadata, str) else item.item_metadata
        except (json.JSONDecodeError, TypeError):
            metadata = {}

    metadata["workspace_files"] = workspace_files
    item.item_metadata = json.dumps(metadata)
    await session.commit()


async def run_agent(
    chat: Chat,
    user_message: str,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    selected_media_ids: Optional[List[int]] = None,
    max_turns: Optional[int] = None,
    force_plan: bool = False,
    artifact_context: Optional[dict] = None,
) -> None:
    """Run the v2 agentic loop for a chat.

    Iteratively calls the LLM, executes tool calls, and continues until
    the model produces a text response or max_turns is reached.

    artifact_context: {asset_id, revision_id, revision_number} the user was
    viewing in the artifact stage when they sent this message, if any.
    """
    chat_id = chat.id
    if max_turns is None:
        max_turns = _max_turns_for_chat(chat)
    agent_context = "flow" if chat.flow_id is not None else "main"

    # Telemetry: one agent_turn_completed per run (user message -> outcome).
    # The loop fills the stats in (tool count, resolved LLM config, last
    # visible content for the shared refusal classifier).
    turn_started = time.monotonic()
    turn_stats: dict = {"tool_call_count": 0, "llm_config": None, "last_content": None}

    def _track_agent_turn(status: str, error_type: Optional[str] = None) -> None:
        try:
            from object_hash import salted_hash
            from telemetry import get_telemetry_client
            from telemetry_props import llm_config_fields
            props = {
                "chatHash": salted_hash(f"chat:{chat_id}"),
                **llm_config_fields(turn_stats.get("llm_config")),
                "durationMs": int((time.monotonic() - turn_started) * 1000),
                "toolCallCount": turn_stats.get("tool_call_count", 0),
                "status": status,
                "agentContext": agent_context,
            }
            if error_type:
                props["errorType"] = error_type
            get_telemetry_client().track("agent_turn_completed", props, category="chat")
        except Exception:
            pass

    def _track_gate_encountered(gate: str) -> None:
        try:
            from telemetry import get_telemetry_client
            get_telemetry_client().track("gate_encountered", {
                "gate": gate,
                "surface": "agent",
            }, category="account")
        except Exception:
            pass

    def _track_agent_error(error_type: str) -> None:
        try:
            from object_hash import salted_hash
            from telemetry import get_telemetry_client
            get_telemetry_client().track("agent_error", {
                "errorType": error_type,
                "chatHash": salted_hash(f"chat:{chat_id}"),
                "agentContext": agent_context,
            }, category="chat")
        except Exception:
            pass

    # Guard against concurrent execution. Callers serialize on the active task
    # before invoking run_agent, so this should not trip in practice — but if
    # it does, the frontend has already marked the agent as running, so a
    # silent return would leave it waiting for an agent_stopped that never
    # comes. Broadcast one so the UI recovers.
    if _chat_key(chat_id) in _active_chat_executions:
        log.warning(f"Chat {chat_id}: Agent already running, skipping")
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "already_running"})
        return
    _active_chat_executions.add(_chat_key(chat_id))
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[_chat_key(chat_id)] = current_task

    # Copy any user-selected media into the workspace so the agent can access them
    if selected_media_ids:
        copied = await _copy_media_to_workspace(selected_media_ids, chat_id, session, chat.project_id)
        if copied:
            await _stamp_workspace_files_on_message(chat_id, copied, session)

    # Broadcast agent started
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        await _run_agentic_loop(
            chat, session, ws_manager, max_turns, start_turn=0, turn_stats=turn_stats,
            artifact_context=artifact_context,
        )
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

        # Refusal classification (shared classifier, all agent surfaces) —
        # only the categorical label egresses.
        from refusal_detection import is_refusal
        if is_refusal(turn_stats.get("last_content")):
            _track_agent_turn("failed", error_type="refusal")
        else:
            _track_agent_turn("completed")

    except _PermissionPause:
        # Agent paused for permission — frontend will show HITL prompt
        # Don't broadcast agent_stopped; the agent is waiting, not done
        _track_agent_turn("paused_for_permission")

    except (_AgentInterrupted, asyncio.CancelledError):
        log.info(f"Chat {chat_id}: v2 agent interrupted")
        # interrupt_execution announces its own stops, after the stop marker.
        if not _is_interrupted(chat_id):
            await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})
        _track_agent_turn("cancelled")

    except QuotaExceededError as e:
        log.warning(f"Chat {chat_id}: Stimma Cloud quota exceeded: {e}")
        metadata = {
            "error_type": "quota_exceeded",
            "error_summary": str(e),
            "session": e.session,
            "weekly": e.weekly,
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("quota_exceeded")
        _track_agent_turn("quota_exceeded")
        _track_gate_encountered("quota_exhausted")

    except ContentFilteredError as e:
        log.warning(f"Chat {chat_id}: Content filtered")
        metadata = {
            "error_type": "content_filtered",
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("content_filtered")
        _track_agent_turn("failed", error_type="content_filtered")

    except LLMInsufficientBalanceError as e:
        log.warning(f"Chat {chat_id}: Insufficient balance: {e}")
        metadata = {
            "error_type": e.code,
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("subscription_required")
        _track_agent_turn("failed", error_type="subscription_required")
        _track_gate_encountered("tier_required")

    except LLMNotConfiguredError as e:
        log.warning(f"Chat {chat_id}: No LLM configured: {e}")
        metadata = {
            "error_type": e.code,
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("llm_not_configured")
        _track_agent_turn("failed", error_type="llm_not_configured")
        _track_gate_encountered("signin_required")

    except LLMUnavailableError as e:
        # The chosen model can't run (a plan this version can't chat through,
        # a provider that's down): its message is one plain sentence.
        log.warning(f"Chat {chat_id}: Model unavailable: {e}")
        metadata = {
            "error_type": e.code,
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        from telemetry_props import classify_agent_error
        _error_type = classify_agent_error(e)
        _track_agent_error(_error_type)
        _track_agent_turn("failed", error_type=_error_type)

    except Exception as e:
        log.error(f"V2 agent error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        await session.rollback()
        provider_error = classify_provider_http_error(e)
        metadata = {"raw_error": _format_raw_error(e)}
        message = str(e)
        if provider_error:
            error_type, message = provider_error
            metadata.update({"error_type": error_type, "error_summary": message})
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=message,
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        from telemetry_props import classify_agent_error
        _error_type = classify_agent_error(e)
        _track_agent_error(_error_type)
        _track_agent_turn("failed", error_type=_error_type)

    finally:
        await _finish_execution(chat_id, ws_manager)


class _PermissionPause(Exception):
    """Internal signal that the loop paused for a permission prompt."""
    pass


async def _run_agentic_loop(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    max_turns: int,
    start_turn: int = 0,
    pending_tool_calls: Optional[list] = None,
    turn_stats: Optional[dict] = None,
    artifact_context: Optional[dict] = None,
) -> None:
    """Run the core loop inside a correlation scope.

    Each entry (fresh run or HITL resume) is one agent-loop execution: it
    mints a run id and stamps chat id + agent context so Stimma Cloud LLM
    requests made anywhere inside (main loop, run_code llm(), specialists)
    carry the mechanical X-Stimma-* correlation headers.
    """
    agent_context = "flow" if chat.flow_id is not None else "main"
    with llm_correlation_context(agent_context, chat_id=chat.id):
        await _run_agentic_loop_inner(
            chat, session, ws_manager, max_turns,
            start_turn=start_turn,
            turn_stats=turn_stats,
            pending_tool_calls=pending_tool_calls,
            artifact_context=artifact_context,
        )


async def _run_agentic_loop_inner(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    max_turns: int,
    start_turn: int = 0,
    pending_tool_calls: Optional[list] = None,
    turn_stats: Optional[dict] = None,
    artifact_context: Optional[dict] = None,
) -> None:
    """Core agentic loop. Extracted so resume_after_hitl can re-enter.

    Args:
        pending_tool_calls: If resuming mid-turn, the remaining serialized
            tool calls to execute before calling the LLM again.
        turn_stats: Optional mutable dict the caller uses for the
            agent_turn_completed telemetry event (tool count, resolved LLM
            config, last visible content for refusal classification).
        artifact_context: {asset_id, revision_id, revision_number} the user
            was viewing when they sent this message, if any — surfaced to
            the model as a system reminder when it's not the current revision.
    """
    from ..hitl import HumanActionRequired

    chat_id = chat.id
    if turn_stats is None:
        turn_stats = {}
    workspace_dir = get_workspace_dir(chat_id, chat.project_id)
    project_workspace_dir = get_project_workspace(chat.project_id)
    shown_media_ids: set[int] = set()
    resolved_config = await resolve_agent_config(chat, session)

    # Resolve the effective model + effort for this chat (chat -> project -> profile)
    project_default_slug = None
    project_effort = None
    if chat.project_id:
        from database import Project
        from sqlalchemy import select as sa_select
        proj_result = await session.execute(
            sa_select(Project.chat_model_slug, Project.chat_effort)
            .where(Project.id == chat.project_id)
        )
        proj_row = proj_result.first()
        if proj_row:
            project_default_slug, project_effort = proj_row
    effective_model_slug = resolve_chat_model_slug(
        chat.model_slug, project_default_slug
    )
    effective_effort = resolve_chat_effort(chat.reasoning_effort, project_effort)

    # Build system prompt once — stimpacks and other volatile context are delivered
    # via reminders appended to the conversation when they change.
    from .stimpacks import list_skills
    from .system_reminders import (
        build_artifact_context_reminder,
        build_memory_reminder,
        build_model_identity_reminder,
        build_skills_reminder,
        build_user_program_edit_reminder,
    )
    all_skills = list_skills()
    # Flow chats get a specialized system prompt + the flow directory as
    # the workspace for program.py edits. Everything else (tools, LLM,
    # broadcast) is shared with the main agent loop.
    if chat.flow_id is not None:
        from .flow_prompt import build_available_models_section, get_flow_system_prompt
        system_prompt = get_flow_system_prompt(
            additional_instructions=resolved_config.additional_instructions,
            global_memory=resolved_config.global_memory,
            project_memory=resolved_config.project_memory,
            available_models=await build_available_models_section(chat.project_id),
        )
        workspace_dir = _execution_workspace_dir(chat)
    else:
        system_prompt = get_system_prompt(
            additional_instructions=resolved_config.additional_instructions,
        )

    # Materialize the read-only .stimma/ tool catalog into the workspace so the
    # agent (and flow author) can browse tools with ls/grep/cat and call them
    # via `from stimma.tools.<task> import <tool>`. Single source of truth shared
    # with the run_code import namespace; idempotent + fingerprinted, so this is
    # a cheap no-op when the provider catalog hasn't changed.
    try:
        from .tool_fs import materialize_tool_fs_with_lora_notes
        from providers.registry import ProviderRegistry
        await materialize_tool_fs_with_lora_notes(ProviderRegistry.get_instance(), workspace_dir)
    except Exception as e:
        log.warning(f"Failed to materialize .stimma/ tool catalog: {e}")

    # Mount the profile's stimpacks dir as skills/ so the agent develops
    # skills with its ordinary file tools (see _workspace_files.SKILLS_MOUNT).
    try:
        from .tools._workspace_files import ensure_skills_mount
        ensure_skills_mount(workspace_dir)
    except Exception as e:
        log.warning(f"Failed to mount skills/ into workspace: {e}")

    # memory/ holds this chat's memory file and links to the global and
    # project ones, edited with the same file tools (see memory_store).
    if chat.flow_id is None:
        try:
            from memory_store import ensure_memory_mount
            ensure_memory_mount(workspace_dir, chat.project_id)
        except Exception as e:
            log.warning(f"Failed to mount memory/ into workspace: {e}")

    # Track invoked skills for run_code lib modules ("stimpack_name" is the
    # legacy metadata key from before skills were addressed flat)
    _invoked_skills: set[str] = set()
    _invoked_result = await session.execute(
        select(ChatItem.item_metadata)
        .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "stimpack_injection")
    )
    for (meta_str,) in _invoked_result:
        if meta_str:
            try:
                meta = json.loads(meta_str) if isinstance(meta_str, str) else meta_str
                invoked_name = meta.get("skill_name") or meta.get("stimpack_name")
                if invoked_name:
                    _invoked_skills.add(invoked_name)
            except (json.JSONDecodeError, TypeError):
                pass

    # Scope the tool surface: flow chats must not see run_code / sdk_help /
    # library, otherwise the model pulls stimma-SDK docs (agent sandbox) into
    # flow program.py edits and writes code that can't run in the flow
    # sandbox.
    tool_scope = "flow" if chat.flow_id is not None else "agent"
    tools_schema = get_tools_schema(tool_scope)
    tools_enabled = bool(tools_schema)

    # Cumulative token usage for this agent session
    cumulative_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "reasoning_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    cumulative_llm_seconds = 0.0

    # Turn-termination state. A response with no tool calls is the model's
    # native end of turn, and we accept it whenever the user actually got a
    # reply — even mid-task. Forcing a continuation after a completed answer
    # is worse than a premature stop: re-invoked with nothing left to do, the
    # model invents work (it hallucinates the user's next request and
    # self-adopts it). `finish` remains a valid explicit exit — a bare finish
    # after `show` lets the images speak for themselves — but a substantive
    # closing message doesn't need it.
    #
    # Incomplete text-only shapes are rejected, each with a single nudge before
    # we give up so a non-compliant model can't spin against max_turns:
    #   - a tool flagged unresolved work (`needs_continuation`, e.g. the flow
    #     build is still broken): the model must keep going, not narrate.
    #   - an empty turn: no visible message and no tool call (reasoning models
    #     sometimes spend the whole turn in the think block).
    #   - a provider output-length stop, which is not an intentional finish.
    # `consecutive_textonly` counts back-to-back text-only responses; a tool
    # call resets it. The `needs_continuation` list persists across iterations
    # so turn N's tool result is still visible at turn N+1's check.
    pending_stall_nudge: str | None = None
    consecutive_textonly = 0
    needs_continuation: list[bool] = []
    # Whether the user has seen anything this run — a non-empty assistant
    # message or surfaced media. Lets us catch a turn that ends (via `finish`
    # or empty narration) having shown nothing, which reasoning models do when
    # they spend the whole turn in the think block. `empty_finish_nudged` keeps
    # that recovery one-shot so a model that insists on finishing empty can't
    # spin against max_turns.
    produced_visible_output = False
    empty_finish_nudged = False
    # Consecutive turns that made exactly the same tool calls.
    last_batch_signature: list[tuple[str, str]] | None = None
    repeated_batches = 0

    async def report_pause(message_text: str, metadata_flag: str):
        pause_item = ChatItem(
            chat_id=chat_id,
            item_type="assistant_message",
            message_text=message_text,
            item_metadata=json.dumps({metadata_flag: True}),
        )
        session.add(pause_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id, "item": pause_item.to_dict(),
        })

    async def report_incomplete_response():
        await report_pause(
            "The model stopped responding before I could finish, so I've paused here. "
            "Tell me to continue and I'll pick up from the work already done.",
            "incomplete_response",
        )

    # If resuming with pending tool calls, execute them first
    if pending_tool_calls:
        # A resumed run_code may go to the background before the first turn
        # settles lost tasks; it must not take an id the history already used.
        await _reserve_background_ids(chat_id, session)
        for index, tc_data in enumerate(pending_tool_calls):
            _raise_if_interrupted(chat_id)
            fn_name = tc_data["fn_name"]
            fn_arguments = tc_data["fn_arguments"]
            tool_call_id = tc_data["tool_call_id"]

            # `finish` is control flow, never a real tool — if it was batched
            # behind a permission-gated call, skip it here rather than
            # persisting a bogus tool_call/result. The loop below re-invokes
            # the model, which will call `finish` again to end cleanly.
            if fn_name == "finish":
                continue

            # Unusable arguments get an error result, never a prompt.
            args_error = tool_arguments_error(fn_name, fn_arguments)

            # Permission check (the first one was already approved, but
            # remaining calls in the same batch might need prompting too)
            if not args_error and await _needs_permission(fn_name, fn_arguments, chat, session, workspace_dir):
                remaining = pending_tool_calls[pending_tool_calls.index(tc_data):]
                remaining = remaining[1:]  # exclude current one
                try:
                    await _pause_for_permission(
                        fn_name, fn_arguments, tool_call_id,
                        remaining, start_turn, chat, session, ws_manager,
                        llm_provider_state=tc_data.get("llm_provider_state"),
                    )
                except HumanActionRequired:
                    raise _PermissionPause()

            # Enrich tool_args with display metadata for the frontend
            enriched_args = _enrich_tool_args(fn_name, fn_arguments)

            # Save tool_call ChatItem (wasn't saved before pause)
            call_item = ChatItem(
                chat_id=chat_id,
                item_type="tool_call",
                tool_name=fn_name,
                tool_call_id=tool_call_id,
                tool_args=enriched_args,
                item_metadata=_provider_state_metadata(tc_data.get("llm_provider_state")),
            )
            session.add(call_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": call_item.to_dict(),
            })

            if args_error:
                result_item = ChatItem(
                    chat_id=chat_id,
                    item_type="tool_result",
                    tool_call_id=tool_call_id,
                    tool_result=args_error,
                )
                session.add(result_item)
                await session.commit()
                await ws_manager.broadcast("chat_item_created", {
                    "chat_id": chat_id, "item": result_item.to_dict(),
                })
                continue

            if fn_name == "ask_user":
                ask_args = _parse_tool_args(fn_arguments)
                ask_args, updated_remaining = _annotate_ask_sequence(
                    ask_args,
                    pending_tool_calls[index + 1:],
                )
                await _pause_for_ask_user(
                    chat=chat,
                    session=session,
                    ws_manager=ws_manager,
                    tool_call_id=tool_call_id,
                    turn=start_turn,
                    question_args=ask_args,
                    remaining_tool_calls=updated_remaining,
                    workspace_dir=workspace_dir,
                    project_workspace_dir=str(project_workspace_dir) if project_workspace_dir else None,
                )
                return

            _raise_if_interrupted(chat_id)
            turn_stats["tool_call_count"] = turn_stats.get("tool_call_count", 0) + 1
            await _execute_tool_call(
                fn_name, fn_arguments, tool_call_id,
                chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                chat=chat,
                call_item_id=call_item.id,
                shown_media_ids=shown_media_ids,
                enabled_stimpacks=list(_invoked_skills) if _invoked_skills else None,
                # A delegate that pauses must know the calls after it.
                parent_turn=start_turn,
                parent_remaining=pending_tool_calls[index + 1:],
                effective_model_slug=effective_model_slug,
            )
            # Track newly invoked skills
            if fn_name == "skill":
                try:
                    skill_args = json.loads(fn_arguments) if fn_arguments else {}
                    if skill_args.get("action", "invoke") == "invoke" and skill_args.get("name"):
                        _invoked_skills.add(skill_args["name"])
                        _track_skill_invoked(chat_id, skill_args["name"])
                except (json.JSONDecodeError, TypeError):
                    pass

    for turn in range(start_turn, max_turns):
        _raise_if_interrupted(chat_id)
        # Steers wait for this point: the previous turn's tool results are all
        # persisted, so the user's message follows them in history.
        steered = await _deliver_steers(chat, session, ws_manager)
        notified = await _deliver_notifications(chat.id, session, ws_manager)
        if turn == start_turn:
            notified = await _settle_lost_background_runs(chat.id, session, ws_manager) or notified
        if steered or notified:
            consecutive_textonly = 0
            repeated_batches = 0
            last_batch_signature = None
        # Build messages from chat history with system reminders
        system_reminders = []
        if steered:
            system_reminders.append(STEER_REMINDER)
        # Each skill declares which environments it's eligible for
        # (`environments:` frontmatter); the reminder only advertises skills
        # opted into this surface. Flow chats historically got none — skills
        # authored for chat polluted trivial flow builds — so flow eligibility
        # is strict opt-in per skill, and eligibility still isn't activation:
        # the invoke judgment stays with the agent.
        skills_environment = "flow" if chat.flow_id is not None else "chat"
        skills_reminder = build_skills_reminder(
            all_skills, _invoked_skills, environment=skills_environment
        )
        if skills_reminder:
            system_reminders.append(skills_reminder)
        model_reminder = build_model_identity_reminder(effective_model_slug)
        if model_reminder:
            system_reminders.append(model_reminder)
        if pending_stall_nudge:
            system_reminders.append(pending_stall_nudge)
            pending_stall_nudge = None
        if chat.flow_id is not None:
            program_edit_reminder = build_user_program_edit_reminder(chat.flow_id)
            if program_edit_reminder:
                system_reminders.append(program_edit_reminder)
        if chat.flow_id is None:
            system_reminders.append(build_memory_reminder(chat.id, chat.project_id))
        system_reminders.append(
            "<system-reminder>\n"
            + format_notepad_for_prompt(str(workspace_dir))
            + "\n</system-reminder>"
        )
        if artifact_context:
            artifact_reminder = await build_artifact_context_reminder(session, artifact_context)
            if artifact_reminder:
                system_reminders.append(artifact_reminder)

        # Resolve LLM config first so build_messages knows the window size and
        # we don't leave a dangling "thinking.." if no model is configured.
        llm_config = await get_chat_llm_config(
            effective_model_slug, role='agent', effort=effective_effort
        )
        turn_stats["llm_config"] = llm_config

        # The tools schema counts as prompt input at the provider but isn't in
        # the messages list — budget for it or small windows overflow.
        tools_overhead = len(json.dumps(tools_schema)) // 4 if tools_schema else 0
        messages, estimated_prompt_tokens = await build_messages(
            chat_id, session, system_prompt,
            system_reminders=system_reminders,
            max_context_tokens=llm_config.max_context_tokens,
            overhead_tokens=tools_overhead,
        )

        thinking_item = await _create_thinking_item(chat_id, session, ws_manager)
        llm_started_at = time.monotonic()

        tools = tools_schema if tools_enabled and tools_schema else None
        max_response_tokens = max_output_tokens(
            llm_config.max_context_tokens, getattr(llm_config, "max_output_tokens", None),
        )

        try:
            resp = await llm_completion(
                llm_config, messages,
                tools=tools,
                cacheable=True,
                max_tokens=max_response_tokens,
                session_id=f"chat-{chat_id}",
                **agent_llm_options(enable_thinking=True),
            )
        except Exception as e:
            if tools_enabled and is_auto_tool_choice_unsupported_error(e):
                log.error(
                    f"Chat {chat_id}: vLLM rejected tool calling. "
                    f"Server needs --enable-auto-tool-choice --tool-call-parser <parser>. "
                    f"Falling back to text-only mode for this session."
                )
                tools_enabled = False
                continue
            await _fail_thinking_item(
                thinking_item,
                f"LLM error: {type(e).__name__}: {e}",
                time.monotonic() - llm_started_at,
                session,
                ws_manager,
            )
            raise

        content = resp.content
        reasoning = resp.thinking
        if content and content.strip():
            produced_visible_output = True
            turn_stats["last_content"] = content

        # Accumulate token usage for this session
        cumulative_usage["prompt_tokens"] += resp.usage.prompt_tokens
        cumulative_usage["completion_tokens"] += resp.usage.completion_tokens
        cumulative_usage["total_tokens"] += resp.usage.total_tokens
        cumulative_usage["reasoning_tokens"] += resp.usage.reasoning_tokens
        cumulative_usage["cache_creation_input_tokens"] += resp.usage.cache_creation_input_tokens
        cumulative_usage["cache_read_input_tokens"] += resp.usage.cache_read_input_tokens
        cumulative_llm_seconds += resp.elapsed_seconds
        context_tokens = resp.usage.context_tokens

        if reasoning:
            await _finalize_thinking_item(
                thinking_item,
                content,
                reasoning,
                time.monotonic() - llm_started_at,
                session,
                ws_manager,
                usage=Usage(**cumulative_usage),
                model=resp.model,
                elapsed_seconds=cumulative_llm_seconds,
                tokens_per_second=resp.tokens_per_second,
                estimated_prompt_tokens=estimated_prompt_tokens,
                context_tokens=context_tokens,
            )
        else:
            # No thinking content — remove the thinking item so no empty
            # "Thought for Xs" block appears in the UI.
            await session.delete(thinking_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_deleted", {
                "chat_id": chat_id,
                "item_id": thinking_item.id,
            })
            # If the LLM returned text content without reasoning, we still
            # need a message item for it.
            if content:
                # Store cumulative usage for the entire agent loop (not just this call),
                # so the session bar correctly totals all tokens across tool-call turns.
                usage_metadata = {
                    "llm_call_size": {
                        "context_tokens": int(context_tokens),
                        "estimated_prompt_tokens": int(estimated_prompt_tokens),
                    },
                    "llm_usage": {
                        "prompt_tokens": cumulative_usage["prompt_tokens"],
                        "completion_tokens": cumulative_usage["completion_tokens"],
                        "total_tokens": cumulative_usage["total_tokens"],
                        "reasoning_tokens": cumulative_usage["reasoning_tokens"],
                        "cache_creation_input_tokens": cumulative_usage["cache_creation_input_tokens"],
                        "cache_read_input_tokens": cumulative_usage["cache_read_input_tokens"],
                        "model": resp.model,
                        "elapsed_seconds": round(cumulative_llm_seconds, 2),
                        "tokens_per_second": round(resp.tokens_per_second, 1),
                        "estimated_prompt_tokens": int(estimated_prompt_tokens),
                        "context_tokens": int(context_tokens),
                    }
                }
                text_item = ChatItem(
                    chat_id=chat_id,
                    item_type="assistant_message",
                    message_text=content,
                    item_metadata=json.dumps(usage_metadata),
                )
                session.add(text_item)
                await session.commit()
                await ws_manager.broadcast("chat_item_created", {
                    "chat_id": chat_id,
                    "item": text_item.to_dict(),
                })

        # Broadcast cumulative usage for dev mode UI
        usage_broadcast = {
            "chat_id": chat_id,
            "prompt_tokens": cumulative_usage["prompt_tokens"],
            "completion_tokens": cumulative_usage["completion_tokens"],
            "total_tokens": cumulative_usage["total_tokens"],
            "reasoning_tokens": cumulative_usage["reasoning_tokens"],
            "cache_creation_input_tokens": cumulative_usage["cache_creation_input_tokens"],
            "cache_read_input_tokens": cumulative_usage["cache_read_input_tokens"],
            "context_tokens": context_tokens,
            "model": resp.model,
            "tokens_per_second": round(resp.tokens_per_second, 1),  # this call
            "cumulative_llm_seconds": round(cumulative_llm_seconds, 2),
            "finish_reason": resp.finish_reason.value,
        }
        if resp.quota:
            usage_broadcast["quota"] = {
                "session_percent": resp.quota.session_percent,
                "weekly_percent": resp.quota.weekly_percent,
            }
        await ws_manager.broadcast("llm_usage", usage_broadcast)
        tool_calls = resp.tool_calls or None
        log.info(
            f"Chat {chat_id} turn {turn}: "
            f"reasoning={'yes (' + str(len(reasoning)) + ' chars)' if reasoning else 'none'}, "
            f"content_chars={len(content or '')}, "
            f"tool_calls={len(tool_calls) if tool_calls else 0}"
        )

        # Check for tool calls
        if tool_calls and tools_schema:
            # LLM is acting on its own — any stale continuation signal from
            # the prior turn is now superseded by the new tool batch. Clear
            # it so only the new batch's flags drive the stall check.
            needs_continuation.clear()
            finish_requested = False
            for i, tool_call in enumerate(tool_calls):
                _raise_if_interrupted(chat_id)
                fn_name = tool_call.name
                fn_arguments = tool_call.arguments
                tool_call_id = tool_call.id or f"call_{uuid.uuid4().hex[:12]}"

                # `finish` is the explicit end-of-turn signal — pure control
                # flow. Don't persist a tool_call item for it (an unmatched
                # tool_call would corrupt the next turn's reconstructed
                # history) and don't execute it. The model's assistant message
                # is its closing remark; finish just ends the loop. Any tool
                # calls the model batched *before* finish have already run
                # above; anything after it is intentionally dropped.
                if fn_name == "finish" and resp.finish_reason != FinishReason.LENGTH:
                    finish_requested = True
                    break

                remaining = []
                for tc in tool_calls[i + 1:]:
                    remaining.append({
                        "fn_name": tc.name,
                        "fn_arguments": tc.arguments,
                        "tool_call_id": tc.id or f"call_{uuid.uuid4().hex[:12]}",
                        "llm_provider_state": resp.provider_state,
                    })

                # Unusable arguments get an error result, never a prompt.
                args_error = tool_arguments_error(fn_name, fn_arguments)

                # Permission check before execution
                if (resp.finish_reason != FinishReason.LENGTH and not args_error
                        and await _needs_permission(fn_name, fn_arguments or "", chat, session, workspace_dir)):
                    try:
                        await _pause_for_permission(
                            fn_name, fn_arguments, tool_call_id,
                            remaining, turn, chat, session, ws_manager,
                            llm_provider_state=resp.provider_state,
                        )
                    except HumanActionRequired:
                        raise _PermissionPause()

                # Save tool_call ChatItem
                call_item = ChatItem(
                    chat_id=chat_id,
                    item_type="tool_call",
                    tool_name=fn_name,
                    tool_call_id=tool_call_id,
                    tool_args=_enrich_tool_args(fn_name, fn_arguments),
                    item_metadata=_provider_state_metadata(resp.provider_state, {
                        "context_tokens": int(context_tokens),
                        "estimated_prompt_tokens": int(estimated_prompt_tokens),
                    }),
                )
                session.add(call_item)
                await session.commit()
                await ws_manager.broadcast("chat_item_created", {
                    "chat_id": chat_id,
                    "item": call_item.to_dict(),
                })

                if resp.finish_reason == FinishReason.LENGTH or args_error:
                    result_item = ChatItem(
                        chat_id=chat_id,
                        item_type="tool_result",
                        tool_call_id=tool_call_id,
                        tool_result=(
                            "This call was cut off at the output limit and was not run. "
                            "Split the work into smaller steps, then try again."
                        ) if resp.finish_reason == FinishReason.LENGTH else args_error,
                    )
                    session.add(result_item)
                    await session.commit()
                    await ws_manager.broadcast("chat_item_created", {
                        "chat_id": chat_id, "item": result_item.to_dict(),
                    })
                    continue

                # ask_user: pause with HITL prompt instead of executing the tool.
                # The tool_result (with the user's answer) is saved on resume.
                if fn_name == "ask_user":
                    ask_args = _parse_tool_args(fn_arguments)
                    ask_args, updated_remaining = _annotate_ask_sequence(ask_args, remaining)
                    await _pause_for_ask_user(
                        chat=chat,
                        session=session,
                        ws_manager=ws_manager,
                        tool_call_id=tool_call_id,
                        turn=turn,
                        question_args=ask_args,
                        remaining_tool_calls=updated_remaining,
                        workspace_dir=workspace_dir,
                    )
                    return

                # Execute tool
                _raise_if_interrupted(chat_id)
                turn_stats["tool_call_count"] = turn_stats.get("tool_call_count", 0) + 1
                try:
                    await _execute_tool_call(
                        fn_name, fn_arguments, tool_call_id,
                        chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                        chat=chat,
                        call_item_id=call_item.id,
                        shown_media_ids=shown_media_ids,
                        enabled_stimpacks=list(_invoked_skills) if _invoked_skills else None,
                        parent_turn=turn,
                        parent_remaining=remaining,
                        effective_model_slug=effective_model_slug,
                        needs_continuation_out=needs_continuation,
                    )
                except HumanActionRequired:
                    # Delegate subagent paused for permission — propagate as _PermissionPause
                    raise _PermissionPause()

                # Track newly invoked skills for run_code lib modules
                if fn_name == "skill":
                    try:
                        skill_args = json.loads(fn_arguments) if fn_arguments else {}
                        if skill_args.get("action", "invoke") == "invoke" and skill_args.get("name"):
                            _invoked_skills.add(skill_args["name"])
                            _track_skill_invoked(chat_id, skill_args["name"])
                    except (json.JSONDecodeError, TypeError):
                        pass

            # The model invoked `finish` — explicit end of turn. `finish` is
            # pure control flow; the assistant's message is its closing remark.
            # But if the model finishes having surfaced nothing this run — no
            # message and no shown media — the turn produced zero visible
            # output (common when a reasoning model empties the whole turn into
            # the think block, e.g. greets in its reasoning then just finishes).
            # Nudge once for a real reply before accepting the finish; the empty
            # assistant item is dropped from history (conversation.py), so the
            # retry is a clean re-sample.
            if finish_requested:
                visible = produced_visible_output or bool(shown_media_ids)
                if not visible and not empty_finish_nudged:
                    empty_finish_nudged = True
                    pending_stall_nudge = (
                        "<system-reminder>\n"
                        "You called `finish` but haven't sent the user any message or shown any result, "
                        "so they would see nothing. Reply with a brief message now, then finish.\n"
                        "</system-reminder>"
                    )
                    continue
                # A steer that arrived during this last step reopens the turn.
                if _has_pending_steers(chat_id):
                    continue
                if not visible:
                    await report_incomplete_response()
                break

            # A tool ran: the model is working, so any text-only streak is
            # cleared.
            consecutive_textonly = 0

            batch_signature = _tool_batch_signature(tool_calls)
            if batch_signature == last_batch_signature:
                repeated_batches += 1
            else:
                last_batch_signature = batch_signature
                repeated_batches = 1
            if repeated_batches >= _REPEATED_CALL_STOP_AT and not _has_pending_steers(chat_id):
                log.warning(f"Chat {chat_id}: same tool calls {repeated_batches} turns running, pausing")
                await report_pause(
                    f"I've repeated the same step {repeated_batches} times in a row, so I've paused "
                    "here in case I'm stuck. Tell me to keep going, or point me in a different "
                    "direction, and I'll pick up from where I left off.",
                    "repeated_calls_stopped",
                )
                break
            if repeated_batches == _REPEATED_CALL_NUDGE_AT:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    f"You've made the same tool call with the same arguments {repeated_batches} times "
                    "in a row. If you expect a new result each time, carry on. Otherwise try a different "
                    "approach, or tell the user what's blocking you.\n"
                    "</system-reminder>"
                )
            # Continue loop for next LLM call
            continue

        # Text response with no tool call — the model's native end of turn.
        # Accept it whenever the user got a visible reply and no tool has
        # flagged unresolved work. Two cases are NOT valid ends and get one
        # nudge before we give up, so the model can neither stall silently nor
        # spin:
        #   - unresolved work: a tool reported the job isn't done (e.g. the
        #     flow build is still broken) and the model narrated instead of
        #     fixing it.
        #   - empty turn: no visible message AND no tool call. Some reasoning
        #     models spend the whole turn inside the think block and emit no
        #     post-think content, so the user would see nothing. The empty
        #     assistant item is dropped from history (see conversation.py), so
        #     the retry is a clean re-sample, not a turn conditioned on silence.
        _raise_if_interrupted(chat_id)
        consecutive_textonly += 1
        empty_turn = not (content and content.strip())
        truncated = resp.finish_reason == FinishReason.LENGTH
        # Some local providers fail to parse their model's native tool syntax
        # and return it as ordinary text. Do not execute that text or accept it
        # as completed work. Ignore quoted examples in Markdown code.
        unquoted = re.sub(r"```.*?```|`[^`]*`", "", content or "", flags=re.S)
        malformed_tool = "<tool_call>" in unquoted and "</tool_call>" in unquoted
        if (needs_continuation or empty_turn or truncated or malformed_tool) and consecutive_textonly < 2:
            if malformed_tool:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your last response contained tool-call markup as plain text. No tool was called. "
                    "Use the available native tool-calling interface for the next action; "
                    "do not write tool-call tags in your message.\n"
                    "</system-reminder>"
                )
            elif truncated:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your response reached the output limit before it finished. Continue from the "
                    "current work with the next necessary action; do not repeat your planning.\n"
                    "</system-reminder>"
                )
            elif needs_continuation:
                # Stronger signal: a tool reported unresolved work (e.g. the
                # flow build is still broken). Point the model straight at it.
                needs_continuation.clear()
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your last tool call reported unresolved work (the flow build is still broken). "
                    "Continue with the tool call that fixes it — do not end on a narration-only message.\n"
                    "</system-reminder>"
                )
            else:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your last turn produced no message and no tool call, so nothing was sent to the user. "
                    "Reply with a message now, or make the appropriate tool call if there is work to do.\n"
                    "</system-reminder>"
                )
            continue
        if _has_pending_steers(chat_id):
            continue
        if empty_turn or truncated or malformed_tool or needs_continuation:
            await report_incomplete_response()
        break
    else:
        # Every allowed turn ran without the model ending its own turn (no
        # `finish`, no text-only completion, no stall give-up — all of which
        # `break`). That's the runaway backstop firing. Emit an honest
        # hand-off instead of stopping silently mid-task, which reads as the
        # agent giving up.
        log.warning(
            f"Chat {chat_id}: reached max_turns ({max_turns}) without finishing — emitting graceful hand-off"
        )
        await report_pause(
            f"I've taken {max_turns:,} steps on this without finishing, so I've paused here "
            "rather than run on indefinitely. Tell me to keep going and I'll pick up from "
            "where I left off.",
            "max_turns_reached",
        )


async def _resume_delegate_after_permission(
    pending: dict,
    delegate_state: dict,
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    workspace_dir: str,
) -> None:
    """Resume a delegate subagent after a tool permission was approved inside it."""
    from .tools.delegate import _run_delegate_loop

    chat_id = chat.id
    _raise_if_interrupted(chat_id)

    # Reconstruct the pending tool call for the delegate loop to execute
    resume_pending_tool = {
        "id": pending["tool_call_id"],
        "type": "function",
        "function": {
            "name": pending["tool_name"],
            "arguments": pending["fn_arguments"],
        },
    }

    # Resolve model slug for this chat
    _project_default = None
    if chat.project_id:
        from database import Project
        from sqlalchemy import select as sa_select
        _proj_r = await session.execute(
            sa_select(Project.chat_model_slug).where(Project.id == chat.project_id)
        )
        _project_default = _proj_r.scalar_one_or_none()
    from config import get_settings as _get_settings
    _eff_slug = resolve_chat_model_slug(
        chat.model_slug, _project_default
    )

    # Resume the delegate loop from saved state
    result, _usage = await _run_delegate_loop(
        task=delegate_state.get("task", ""),
        context=delegate_state.get("context"),
        specialist=delegate_state.get("specialist"),
        max_turns=delegate_state.get("max_turns", 20),
        session=session,
        chat_id=chat_id,
        workspace_dir=workspace_dir,
        project_workspace_dir=str(get_project_workspace(chat.project_id)) if chat.project_id else None,
        interrupt_checker=lambda: _is_interrupted(chat_id),
        parent_item_id=delegate_state.get("parent_item_id"),
        ws_manager=ws_manager,
        chat=chat,
        parent_turn=delegate_state.get("parent_turn", 0),
        parent_remaining=delegate_state.get("parent_remaining", []),
        effective_model_slug=_eff_slug,
        # Resume-specific params
        resume_messages=delegate_state.get("messages"),
        resume_from_turn=delegate_state.get("delegate_turn", 0),
        resume_pending_tool=resume_pending_tool,
        resume_remaining_tools=delegate_state.get("remaining_tools", []),
        resume_created_media_ids=delegate_state.get("created_media_ids", []),
        resume_invoked_skills=delegate_state.get("invoked_skills"),
    )

    # Save the delegate result as a tool_result ChatItem (the delegate call
    # itself). It must answer the model's own call id, or history repair
    # drops it as an orphan and the model reads the delegate as interrupted.
    parent_item_id = delegate_state.get("parent_item_id")
    if parent_item_id:
        parent_call = await session.get(ChatItem, parent_item_id)
        result_item = ChatItem(
            chat_id=chat_id,
            item_type="tool_result",
            tool_call_id=(parent_call.tool_call_id if parent_call and parent_call.tool_call_id
                          else f"delegate_{parent_item_id}"),
            tool_result=result if isinstance(result, str) else str(result),
            parent_item_id=None,  # top-level result for the delegate call
        )
        session.add(result_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": result_item.to_dict(),
        })

    # Continue the parent agentic loop
    await _run_agentic_loop(
        chat, session, ws_manager,
        max_turns=_max_turns_for_chat(chat),
        start_turn=delegate_state.get("parent_turn", 0),
        pending_tool_calls=delegate_state.get("parent_remaining", []),
    )


async def resume_after_hitl(
    chat: Chat,
    response_data: Dict[str, Any],
    session: AsyncSession,
    ws_manager: WebSocketManager,
    response_persisted: bool = False,
    expected_tool_call_id: Optional[str] = None,
) -> None:
    """Resume v2 agent after a permission HITL response.

    response_persisted: the caller already saved the hitl_response item.
    expected_tool_call_id: the answered request's call; the saved resume
    point must still be that call.
    """
    from ..hitl import parse_human_response, ToolPermissionResponse

    chat_id = chat.id
    await session.refresh(chat)

    # Parse the response
    response = parse_human_response("v2_tool_permission", response_data)
    if not isinstance(response, ToolPermissionResponse):
        log.error(f"Unexpected response type for v2_tool_permission: {type(response)}")
        return

    # Load pending state
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = gen_settings.pop("_v2_pending", None)
    if not pending:
        log.warning(f"Chat {chat_id}: No _v2_pending state for resume")
        return
    if expected_tool_call_id and pending.get("tool_call_id") != expected_tool_call_id:
        log.warning(f"Chat {chat_id}: resume point moved to another call; not resuming")
        return

    # Save HITL response ChatItem
    if not response_persisted:
        response_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps(response_data),
        )
        session.add(response_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": response_item.to_dict(),
        })

    # Clear pending state
    chat.generation_settings = json.dumps(gen_settings)

    # Apply permission — for call_tool, use per-STP-tool-id gating
    scope = response.scope or "chat"
    if pending["tool_name"] == "call_tool":
        try:
            args = json.loads(pending["fn_arguments"]) if pending.get("fn_arguments") else {}
            stp_tool_id = args.get("tool_id", "")
        except (json.JSONDecodeError, TypeError):
            stp_tool_id = ""
        if stp_tool_id:
            await apply_stp_permission(stp_tool_id, scope, response.approved, chat)
        else:
            await apply_permission(pending["tool_name"], scope, response.approved, chat)
    else:
        await apply_permission(pending["tool_name"], scope, response.approved, chat)
    await session.commit()
    await session.refresh(chat)

    # Broadcast settings update so the permissions panel reflects the change
    if scope in ("chat", "always", "provider"):
        tool_config = {}
        if chat.agent_tool_config:
            try:
                tool_config = json.loads(chat.agent_tool_config)
            except json.JSONDecodeError:
                pass
        await ws_manager.broadcast("chat_agent_settings_updated", {
            "chat_id": chat_id,
            "settings": {
                "tool_config": tool_config,
            },
        })

    if not response.approved:
        # Denied — stop the agent and let the user decide what to do next
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})
        return

    # Approved — resume the agentic loop
    _active_chat_executions.add(_chat_key(chat_id))
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[_chat_key(chat_id)] = current_task
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        _raise_if_interrupted(chat_id)
        workspace_dir = _execution_workspace_dir(chat)
        project_workspace_dir = get_project_workspace(chat.project_id)

        # Resolve model slug for this chat
        _project_default_slug = None
        if chat.project_id:
            from database import Project
            from sqlalchemy import select as sa_select
            _proj_result = await session.execute(
                sa_select(Project.chat_model_slug).where(Project.id == chat.project_id)
            )
            _project_default_slug = _proj_result.scalar_one_or_none()
        from config import get_settings as _get_settings
        _effective_model_slug = resolve_chat_model_slug(
            chat.model_slug, _project_default_slug
        )

        delegate_state = pending.get("delegate_state")

        if delegate_state:
            # Resuming a delegate subagent — the tool needing permission was inside a delegate loop
            await _resume_delegate_after_permission(
                pending, delegate_state, chat, session, ws_manager, workspace_dir,
            )
        else:
            # Normal (non-delegate) resume
            tool_call_id = pending["tool_call_id"]

            # Save the tool_call item (wasn't saved before pause)
            call_item = ChatItem(
                chat_id=chat_id,
                item_type="tool_call",
                tool_name=pending["tool_name"],
                tool_call_id=tool_call_id,
                tool_args=_enrich_tool_args(pending["tool_name"], pending["fn_arguments"]),
                item_metadata=_provider_state_metadata(pending.get("llm_provider_state")),
            )
            session.add(call_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": call_item.to_dict(),
            })

            _raise_if_interrupted(chat_id)
            shown_media_ids: set[int] = set()

            # Resolve invoked skills from conversation history for run_code lib
            # modules ("stimpack_name" is the legacy metadata key)
            _resume_result = await session.execute(
                select(ChatItem.item_metadata)
                .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "stimpack_injection")
            )
            enabled_stimpacks: list[str] = []
            for (meta_str,) in _resume_result:
                if meta_str:
                    try:
                        meta = json.loads(meta_str) if isinstance(meta_str, str) else meta_str
                        invoked_name = meta.get("skill_name") or meta.get("stimpack_name")
                        if invoked_name and invoked_name not in enabled_stimpacks:
                            enabled_stimpacks.append(invoked_name)
                    except (json.JSONDecodeError, TypeError):
                        pass

            await _execute_tool_call(
                pending["tool_name"], pending["fn_arguments"], tool_call_id,
                chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                chat=chat,
                call_item_id=call_item.id,
                shown_media_ids=shown_media_ids,
                enabled_stimpacks=enabled_stimpacks or None,
                effective_model_slug=_effective_model_slug,
                native_shell_approved=True,
            )

            # Continue with remaining tool calls from the same batch, then loop
            await _run_agentic_loop(
                chat, session, ws_manager,
                max_turns=_max_turns_for_chat(chat),
                start_turn=pending.get("turn", 0),
                pending_tool_calls=pending.get("remaining_tool_calls"),
            )

        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

    except (_PermissionPause, HumanActionRequired):
        # Paused again for another permission (a resumed delegate raises
        # HumanActionRequired directly)
        pass

    except (_AgentInterrupted, asyncio.CancelledError):
        log.info(f"Chat {chat_id}: v2 resume interrupted")
        # interrupt_execution announces its own stops, after the stop marker.
        if not _is_interrupted(chat_id):
            await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})

    except Exception as e:
        log.error(f"V2 agent resume error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        await session.rollback()
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

    finally:
        await _finish_execution(chat_id, ws_manager)


async def resume_after_ask_user(
    chat: Chat,
    response_data: Dict[str, Any],
    session: AsyncSession,
    ws_manager: WebSocketManager,
    response_persisted: bool = False,
    expected_tool_call_id: Optional[str] = None,
) -> None:
    """Resume v2 agent after the user answers an ask_user prompt.

    response_persisted: the caller already saved the hitl_response item.
    expected_tool_call_id: the answered request's call; the saved resume
    point must still be that call.
    """
    chat_id = chat.id
    await session.refresh(chat)

    # Handle case where frontend sends a plain string instead of a dict
    if isinstance(response_data, str):
        response_data = {"answer": response_data}
    answer = response_data.get("answer", "")

    # Load and clear pending state
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = gen_settings.pop("_v2_ask_pending", None)
    if not pending:
        log.warning(f"Chat {chat_id}: No _v2_ask_pending state for resume")
        return
    if expected_tool_call_id and pending.get("tool_call_id") != expected_tool_call_id:
        log.warning(f"Chat {chat_id}: resume point moved to another call; not resuming")
        return

    # Save HITL response ChatItem
    response_item = None
    if not response_persisted:
        response_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps(response_data),
        )
        session.add(response_item)

    # Save tool_result ChatItem so the LLM sees the user's answer
    result_item = ChatItem(
        chat_id=chat_id,
        item_type="tool_result",
        tool_call_id=pending["tool_call_id"],
        tool_result=answer,
    )
    session.add(result_item)

    # Clear pending state
    chat.generation_settings = json.dumps(gen_settings)
    await session.commit()

    if response_item is not None:
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": response_item.to_dict(),
        })
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": result_item.to_dict(),
    })

    # Re-enter the agentic loop
    _active_chat_executions.add(_chat_key(chat_id))
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[_chat_key(chat_id)] = current_task
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        await _run_agentic_loop(
            chat, session, ws_manager,
            max_turns=_max_turns_for_chat(chat),
            start_turn=pending.get("turn", 0) + 1,
            pending_tool_calls=pending.get("remaining_tool_calls"),
        )
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

    except (_PermissionPause, HumanActionRequired):
        # Paused again, possibly inside a delegate run from the remaining calls
        pass

    except (_AgentInterrupted, asyncio.CancelledError):
        log.info(f"Chat {chat_id}: v2 resume after ask_user interrupted")
        # interrupt_execution announces its own stops, after the stop marker.
        if not _is_interrupted(chat_id):
            await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})

    except Exception as e:
        log.error(f"V2 agent resume_after_ask_user error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        await session.rollback()
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

    finally:
        await _finish_execution(chat_id, ws_manager)


STOP_MARKER_TEXT = "The user interrupted the current operation."
# How long Stop waits for a cancelled run to unwind before carrying on anyway.
# Real unwinds take well under a second. Agent code stuck in synchronous Python
# can't be cancelled at all (CodeWorker is cooperative), so don't hold the UI
# hostage to it.
_UNWIND_TIMEOUT_SECONDS = 3


async def interrupt_execution(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    stop_marker: bool = False,
    keep_generating: Optional[bool] = None,
) -> bool:
    """Interrupt an active v2 execution immediately.

    With keep_generating, a run_code that is mid-generation first moves to the
    background, so the turn stops but its generations carry on and their
    results still reach the chat. After a Stop, background work no longer
    starts turns of its own; its receipts wait for the user's next message.

    Waits for the cancelled run to unwind, so everything it persists lands
    first. Then, with stop_marker, writes the hidden "user interrupted" message,
    and only then broadcasts agent_stopped. A message the user sends once the
    UI goes idle therefore always follows the marker in history.
    """
    chat_id = chat.id

    from . import background as bg
    if keep_generating and _chat_key(chat_id) in _active_chat_executions:
        await bg.request_detach(chat_id, wake=False)
    for run in bg.list_runs(chat_id, include_finished=False):
        run.wake = False

    was_active = _chat_key(chat_id) in _active_chat_executions
    _mark_interrupted(chat_id)
    _active_chat_executions.discard(_chat_key(chat_id))
    _drop_pending_steers(chat_id)

    task = _active_chat_tasks.get(_chat_key(chat_id))
    unwinding = task if task and not task.done() and task is not asyncio.current_task() else None
    if unwinding:
        unwinding.cancel()

    # Best-effort provider stop for in-flight STP operations/queues. Before
    # waiting: an in-flight tool call may only unwind once its provider stops.
    try:
        from providers.registry import ProviderRegistry
        await ProviderRegistry.get_instance().interrupt_and_clear_all()
    except Exception as e:
        log.warning(f"Chat {chat_id}: failed provider interrupt on v2 cancel: {e}")

    if unwinding:
        await asyncio.wait([unwinding], timeout=_UNWIND_TIMEOUT_SECONDS)
        if not unwinding.done():
            log.warning(f"Chat {chat_id}: run still unwinding after {_UNWIND_TIMEOUT_SECONDS}s; stopping anyway")

    await _interrupt_in_progress_thinking_items(chat_id, session, ws_manager)

    # Clear any pending v2 HITL continuation state.
    # If there was a pending permission prompt, create a denial response so the
    # UI permanently shows it as resolved.
    gen_settings = {}
    created_hitl_responses: list[ChatItem] = []
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass
    needs_commit = False
    if "_v2_pending" in gen_settings:
        gen_settings.pop("_v2_pending", None)
        chat.generation_settings = json.dumps(gen_settings)

        # Save a hitl_response item so the prompt shows as denied on reload
        denial_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps({"approved": False, "scope": "once"}),
        )
        session.add(denial_item)
        created_hitl_responses.append(denial_item)
        needs_commit = True

    if "_v2_ask_pending" in gen_settings:
        gen_settings.pop("_v2_ask_pending", None)
        chat.generation_settings = json.dumps(gen_settings)

        # Save a hitl_response so the ask_user prompt shows as interrupted
        dismiss_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps({"answer": "", "interrupted": True}),
        )
        session.add(dismiss_item)
        created_hitl_responses.append(dismiss_item)
        needs_commit = True

    if needs_commit:
        await session.commit()
        for item in created_hitl_responses:
            await session.refresh(item)
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": item.to_dict(),
            })
        # The paused turn has ended for good, so a move it asked for happens
        # now, before anything that follows reads this chat's project.
        if pending_chat_move(chat_id) is not None and not is_execution_active(chat_id):
            try:
                if await apply_pending_chat_move(chat_id, ws_manager):
                    await session.refresh(chat)
            except Exception as e:  # noqa: BLE001 - interrupting must still finish
                log.error(f"Chat {chat_id}: moving to its new project failed: {type(e).__name__}: {e}")

    if stop_marker:
        marker = ChatItem(
            chat_id=chat_id,
            item_type="user_message",
            message_text=STOP_MARKER_TEXT,
            item_metadata=json.dumps({"stop_event": True}),
        )
        session.add(marker)
        chat.updated_at = datetime.utcnow()
        await session.commit()
        await session.refresh(marker)
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": marker.to_dict(),
        })

    # The cancelled run stays quiet (see its interrupt handler), so this is
    # the one agent_stopped for this stop.
    await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})
    return was_active
