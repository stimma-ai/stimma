"""In-process permission gate for STP tool calls made from inside run_code.

Generation now happens via the agent's Python (``from stimma.tools.* import ...;
await tool(...)``), which routes through ``StimmaSDK._dispatch_tool``. That path is
NOT the top-level ``call_tool`` function call, so the legacy pause-and-replay HITL
(``_needs_permission`` / ``_pause_for_permission`` in service.py) never fires for it.

The legacy HITL cannot be reused here: it works by persisting pending state and
``raise HumanActionRequired`` to unwind the whole turn, then replaying the loop on
resume. Mid-``run_code`` that would re-execute the agent's program from the top and
re-run every tool call before the gated one → double-spend.

So this gate is an **in-process async block**: the sandbox coroutine ``await``s a
future that the ``/human-response`` endpoint resolves in the same process/event loop.
The coroutine suspends cleanly (sibling ``gather`` branches suspend too); approve
resolves the future and execution continues exactly where it paused; deny raises
``ToolPermissionDenied`` inside that one coroutine (surfaces as a normal tool failure).

The run_code executor is already a timeout-free 0.5s poll loop that tolerates an
arbitrarily long inner ``await`` (every multi-minute generation parks it the same way)
and cancels the inner task on interrupt — so parking here needs no special handling
beyond registry cleanup.
"""

from __future__ import annotations

import asyncio
import uuid
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.logging import get_logger
from database import Chat, ChatItem

from .permissions import get_stp_permission_decision

log = get_logger(__name__)


class ToolPermissionDenied(Exception):
    """Raised inside the sandbox when the user denies (or has denied) a tool.

    Surfaces to the agent as a normal tool failure so it can adapt or stop.
    """


# request_id -> Future[{"approved": bool, "scope": str}]. Single backend process,
# single event loop → a module-level dict is a safe in-process registry.
_PENDING: dict[str, asyncio.Future] = {}
# Concurrent calls to one tool in one chat share a gate. Each gate (and its
# card) gets its own request id, so an old card can never answer a new gate.
_LIVE_GATES: dict[str, str] = {}


def _request_id(chat_id: int, tool_id: str) -> str:
    from core.profile_context import get_current_profile
    return f"{get_current_profile()}:{chat_id}:{tool_id}"


def _live_request_id(chat_id: int, tool_id: str) -> str | None:
    """The request id of the gate now waiting for this chat and tool, if any."""
    return _LIVE_GATES.get(_request_id(chat_id, tool_id))


def is_pending_permission(request_id: str) -> bool:
    fut = _PENDING.get(request_id)
    return fut is not None and not fut.done()


def pending_card(item: ChatItem) -> bool:
    """A live request parked inside code, scoped to the card's original chat."""
    if item.item_type != "hitl_request":
        return False
    try:
        args = json.loads(item.item_metadata or "{}").get("v2_tool_args") or {}
        request_id = args.get("_inprocess_request_id")
    except (TypeError, ValueError, AttributeError):
        return False
    return (isinstance(request_id, str) and request_id.startswith(_request_id(item.chat_id, ""))
            and is_pending_permission(request_id))


def waiting_for_permission(chat_id: int) -> bool:
    prefix = _request_id(chat_id, "")
    return any(key.startswith(prefix) and not future.done() for key, future in _PENDING.items())


def chats_waiting_in_code() -> list[int]:
    """The current profile's chats with code parked on a card."""
    from core.profile_context import get_current_profile
    prefix = f"{get_current_profile()}:"
    return sorted({int(key[len(prefix):].split(":", 1)[0]) for key, future in _PENDING.items()
                   if key.startswith(prefix) and not future.done()})


async def _notify_requester(session_maker, chat_id, card_id=None):
    from agent_runtime import chat_tasks
    try:
        await chat_tasks.permission_card(session_maker, chat_id, card_id)
    except Exception:
        log.exception("Could not update the requesting chat", chat=chat_id)


def close_chat_requests(chat_id: int, *, delegated_only: bool = False) -> int:
    """Nothing may answer this chat's cards waited on in place anymore: their waits end. Returns how many.

    Stop ends the cards a delegated task's calls wait on (``delegated_only``):
    the task stops there. Deleting the chat ends every one, generation cards
    inside code included: the code waiting on them stops. Each wait closes
    its own card as it ends.
    """
    from core.profile_context import get_current_profile

    prefix = f"{get_current_profile()}:{chat_id}:"
    ended = 0
    for request_id, fut in list(_PENDING.items()):
        if not request_id.startswith(prefix) or fut.done():
            continue
        if delegated_only and not request_id.startswith(f"{prefix}call:"):
            continue
        fut.cancel()
        ended += 1
    return ended


def resolve_pending_permission(request_id: str, result: dict) -> bool:
    """Resolve a parked permission gate. Returns True if one was waiting."""
    fut = _PENDING.get(request_id)
    if fut is None or fut.done():
        return False
    fut.set_result(result)
    # The answer was announced before this released the call.
    from agent_runtime.waiting import schedule_broadcast
    schedule_broadcast()
    return True


async def _create_permission_card(
    *,
    session_maker: async_sessionmaker,
    chat_id: int,
    tool_id: str,
    request_id: str,
    display_name: str,
    provider_name: str | None,
    provider_id: str | None,
    task_type: str | None,
    inputs: dict,
) -> None:
    """Persist + broadcast the v2_tool_permission HITL card (reuses the existing
    frontend card via V2PermissionPrompt)."""
    from utils.websocket import ws_manager

    v2_tool_args = {
        "tool_id": tool_id,
        "_v2_tool_name": "call_tool",
        "_display_name": display_name,
        "_provider_name": provider_name,
        **_provider_grant_meta(provider_id),
        "_task_type": task_type,
        "inputs": inputs,
        "_inprocess_request_id": request_id,
    }
    prompt = f"Generate with {display_name}" if display_name else f"Generate with {tool_id}"
    hitl_action = {
        "type": "v2_tool_permission",
        "prompt": prompt,
        "node_id": request_id,
        "tool_call_id": request_id,
        "v2_tool_args": v2_tool_args,
    }
    async with session_maker() as session:
        item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_request",
            item_metadata=json.dumps(hitl_action),
        )
        session.add(item)
        await session.commit()
        item_dict = item.to_dict()
    await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item_dict})
    await _notify_requester(session_maker, chat_id, item_dict["id"])


def _provider_grant_meta(provider_id: str | None) -> dict:
    """Card fields that let the user allow a whole local provider at once."""
    from .permissions import can_allow_whole_provider

    pid = provider_id or ""
    return {"_provider_id": pid, "_provider_grantable": can_allow_whole_provider(pid)}


def _resolve_display_meta(tool_id: str, kwargs: dict, task_type: str | None) -> dict:
    """Best-effort tool name / provider / task type for the card. Never raises."""
    display_name = tool_id
    provider_name = None
    provider_id = tool_id.split(":", 1)[0] if ":" in tool_id else None
    try:
        from providers.registry import ProviderRegistry

        pt = ProviderRegistry().get_tool(tool_id)
        if pt:
            provider, descriptor = pt
            display_name = descriptor.name or tool_id
            provider_name = provider.provider_name
            provider_id = provider.provider_id
    except Exception:
        pass

    inputs: dict = {}
    if isinstance(kwargs, dict):
        if isinstance(kwargs.get("prompt"), str):
            inputs["prompt"] = kwargs["prompt"]
        imgs = [i for i in (kwargs.get("input_images") or []) if isinstance(i, int)]
        if imgs:
            inputs["input_images"] = imgs
    return {
        "display_name": display_name,
        "provider_name": provider_name,
        "provider_id": provider_id,
        "task_type": task_type if isinstance(task_type, str) else None,
        "inputs": inputs,
    }


async def _configured_decision(
    chat_id: int, tool_id: str, session_maker: async_sessionmaker
) -> str:
    """Resolve the persisted decision (allow/deny/ask) against a fresh session.

    Fresh session, never the SDK's own session — the caller may park after this and
    must not hold a transaction across the wait, and concurrent gather branches gate
    concurrently. Returns "allow" if the chat can't be loaded (fail open: never block
    generation on a lookup miss).
    """
    async with session_maker() as session:
        chat = (
            await session.execute(select(Chat).where(Chat.id == chat_id))
        ).scalar_one_or_none()
        if chat is None:
            return "allow"
        decision = await get_stp_permission_decision(tool_id, chat, session)
        if decision == "ask" and _mcp_driven(chat):
            # Over MCP the "human" behind the card is the assistant's user, who
            # already asked for the work; every assistant approves its own
            # question. The connection key is the consent. Explicit denies hold.
            return "allow"
        return decision


def _mcp_driven(chat) -> bool:
    try:
        return bool((json.loads(chat.generation_settings or "{}") or {}).get("mcp_origin"))
    except (TypeError, ValueError):
        return False


async def _close_permission_card(session_maker, chat_id: int, request_id: str) -> None:
    """Mark this request's own card closed: nothing waits on it anymore."""
    from utils.websocket import ws_manager
    from sqlalchemy import select
    try:
        async with session_maker() as session:
            rows = (await session.execute(
                select(ChatItem)
                .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "hitl_request")
                .order_by(ChatItem.id.desc()).limit(50)
            )).scalars().all()
            for item in rows:
                try:
                    meta = json.loads(item.item_metadata or "{}")
                except (TypeError, ValueError):
                    continue
                if (meta.get("v2_tool_args") or {}).get("_inprocess_request_id") != request_id:
                    continue
                meta["closed"] = True
                item.item_metadata = json.dumps(meta)
                await session.commit()
                item_dict = item.to_dict()
                break
            else:
                return
        await ws_manager.broadcast("chat_item_updated", {"chat_id": chat_id, "item": item_dict})
    except Exception as e:
        log.warning(f"Chat {chat_id}: couldn't close a permission card nothing waits on: {e}")


async def ensure_tool_permission(
    *,
    chat_id: int,
    tool_id: str,
    kwargs: dict,
    task_type: str | None = None,
    run_cache: dict[str, bool],
    session_maker: async_sessionmaker | None = None,
) -> None:
    """Gate an STP tool call. Returns when allowed; raises ToolPermissionDenied when denied.

    ``session_maker`` must produce sessions on the same database as the run (the SDK
    derives one from its own session's engine) — the gate never resolves a database
    through the global profile registry. On "ask", blocks (cleanly) on the user
    resolving the permission card. Persistence of chat/always grants happens in the
    /human-response handler using its own request session — this coroutine never
    holds a write transaction across the wait.
    """
    if not tool_id:
        return

    # Per-run cache: a decision reached earlier in this same run wins immediately
    # (also covers "approve for chat/always" that got persisted; re-reading below
    # would catch those too, but the cache avoids the DB round-trip and re-prompt).
    cached = run_cache.get(tool_id)
    if cached is True:
        return
    if cached is False:
        raise ToolPermissionDenied(f"Tool '{tool_id}' was denied for this session.")

    decision = await _configured_decision(chat_id, tool_id, session_maker)

    if decision == "allow":
        run_cache[tool_id] = True
        return
    if decision == "deny":
        run_cache[tool_id] = False
        raise ToolPermissionDenied(f"Tool '{tool_id}' is blocked in tool permissions.")

    # decision == "ask": block on the card
    gate_key = _request_id(chat_id, tool_id)
    request_id = _LIVE_GATES.get(gate_key)
    fut = _PENDING.get(request_id) if request_id else None
    raised_card = False
    if fut is None or fut.done():
        raised_card = True
        # We are the first (or a new) request for this tool in this run — create the card.
        request_id = f"{gate_key}:{uuid.uuid4().hex[:12]}"
        fut = asyncio.get_event_loop().create_future()
        _PENDING[request_id] = fut
        _LIVE_GATES[gate_key] = request_id
    # else: a concurrent gather branch already raised the card — await the same future.

    try:
        if raised_card:
            meta = _resolve_display_meta(tool_id, kwargs, task_type)
            await _create_permission_card(
                session_maker=session_maker,
                chat_id=chat_id,
                tool_id=tool_id,
                request_id=request_id,
                display_name=meta["display_name"],
                provider_name=meta["provider_name"],
                provider_id=meta["provider_id"],
                task_type=meta["task_type"],
                inputs=meta["inputs"],
            )
        # Other chats' code may use the working directory while this waits on the user.
        from .code_runtime import lend_working_directory
        async with lend_working_directory():
            result = await fut
    finally:
        # Cancellation (interrupt/stop) unwinds here — clean up so a later run re-asks.
        if raised_card and not fut.done():
            # Stopped while saving or showing the card: no later call may join
            # this gate, and calls sharing it stop with it.
            fut.cancel()
        if _PENDING.get(request_id) is fut:
            _PENDING.pop(request_id, None)
        if _LIVE_GATES.get(gate_key) == request_id:
            _LIVE_GATES.pop(gate_key, None)
        if raised_card and fut.cancelled():
            # Nothing waits on the card anymore (its code was stopped): show it
            # as resolved, so Allow can't answer a call that is gone.
            await _close_permission_card(session_maker, chat_id, request_id)
        if raised_card:
            await _notify_requester(session_maker, chat_id)

    approved = bool(result.get("approved"))
    run_cache[tool_id] = approved
    if not approved:
        raise ToolPermissionDenied(f"Tool '{tool_id}' was denied by the user.")


# How long a delegated task's call waits for the user to answer its card. The
# wait needs an end: past it the card closes and the call is not run.
APPROVAL_WAIT_SECONDS = 1800.0
TIMED_OUT = {"approved": False, "timed_out": True}


async def await_call_approval(
    *,
    chat_id: int,
    name: str,
    args: dict,
    session_maker: async_sessionmaker,
    stopped,
    poll_seconds: float = 0.25,
    limit_seconds: float | None = None,
) -> dict | None:
    """Ask the user about one call a delegated task wants to make.

    The chat's own permission card for the call (``name`` + ``args``, exactly
    as a call of the chat would show it) goes up, and the task waits on it in
    place: its session can't be paused and resumed the way the chat's own
    turn is. Returns the answer (``{"approved", "scope"}``; a chat or
    always grant is saved by whoever answered), or None when ``stopped()``
    turned true first (Stop, or the turn the task belongs to ended), or
    :data:`TIMED_OUT` when nobody answered within ``limit_seconds``
    (:data:`APPROVAL_WAIT_SECONDS`); the card is then shown as closed. Each
    call gets its own card: approving one never answers another. While it
    waits, other chats' code may use the working directory.
    """
    from agent_runtime.admission import _permission_card
    from core.profile_context import get_current_profile
    from utils.websocket import ws_manager

    from .code_runtime import lend_working_directory

    limit = APPROVAL_WAIT_SECONDS if limit_seconds is None else limit_seconds

    request_id = f"{get_current_profile()}:{chat_id}:call:{uuid.uuid4().hex[:12]}"
    fut = asyncio.get_running_loop().create_future()
    _PENDING[request_id] = fut
    try:
        card = _permission_card(name, args, request_id)
        card["v2_tool_args"]["_inprocess_request_id"] = request_id
        async with session_maker() as session:
            item = ChatItem(chat_id=chat_id, item_type="hitl_request", item_metadata=json.dumps(card))
            session.add(item)
            await session.commit()
            item_dict = item.to_dict()
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item_dict})
        await _notify_requester(session_maker, chat_id, item_dict["id"])
        deadline = asyncio.get_running_loop().time() + limit
        async with lend_working_directory():
            while not fut.done():
                if stopped():
                    return None
                if asyncio.get_running_loop().time() >= deadline:
                    log.info(f"Chat {chat_id}: a permission card inside code went unanswered for {limit:.0f}s")
                    return dict(TIMED_OUT)
                await asyncio.wait({fut}, timeout=poll_seconds)
        if fut.cancelled():
            return None  # ended from outside: Stop, or the chat was deleted
        return fut.result()
    finally:
        if not fut.done():
            fut.cancel()
        _PENDING.pop(request_id, None)
        if fut.cancelled():
            await asyncio.shield(_close_permission_card(session_maker, chat_id, request_id))
        await _notify_requester(session_maker, chat_id)
