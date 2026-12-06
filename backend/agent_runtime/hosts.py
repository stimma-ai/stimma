"""Where each of a chat's tools runs: on the server, in the app screen that owns the chat, or in the caller.

- **server**: Stimma's agent tools (the registry's ``agent`` and ``flow``
  scopes). Dispatch runs them under the ledger, as it always has.
- **client**: the open app screen that owns a scoped chat runs them (the tool
  screen's editor controls). The call is written as a tool_call item, sent to
  that screen over its WebSocket (``client_tool_call``), and waited for until
  the screen posts the result back; the result becomes the tool_result item.
  No owner, or the owner gone mid-call, fails the call with a short note and
  stops the turn. These calls are quick and get no job-ledger row.
- **caller**: backend code that opened a scoped chat attached its own handlers
  (kept in memory; after a restart the call says it can't run until they're
  attached again).

A chat's list can combine hosts. The MCP endpoint (``mcp.tools``) and the
in-process driver read the same list (:func:`tools_for`), and every call goes
through ``dispatch.call``, which sends client and caller calls here.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from core.logging import get_logger

from .ledger import Receipt

log = get_logger(__name__)

SERVER_SCOPES = frozenset({"agent", "flow"})
# Server tools that only read: Claude Code runs them side by side, as the in-process driver does.
READ_ONLY = frozenset({"read_file", "glob", "grep", "view_image", "media_info", "sdk_help"})
# Harnesses end turns on their own; only the in-process driver offers finish.
NOT_OFFERED = frozenset({"finish"})

CLIENT_CALL_SECONDS = 60.0
PROGRESS_EVERY_SECONDS = 15.0
CLOSED_TEXT = "Error: The editor was closed, so this wasn't done."
CLIENT_TIMEOUT_TEXT = ("Error: The editor didn't answer in time, so this may not have been done. "
                       "Check the editor's state before trying again.")
STOPPED_TEXT = "Error: Stopped before it finished."
NOT_ATTACHED_TEXT = "Error: This tool isn't available right now, so the call was not run. Carry on without it."
NO_CHAT_TEXT = "Error: This chat is no longer available, so the call was not run."


@dataclass(frozen=True)
class HostedTool:
    name: str
    description: str
    parameters: dict
    host: str  # "server" | "client" | "caller"
    read_only: bool = False

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


@dataclass(frozen=True)
class CallerTool:
    """A tool backend code offers in a scoped chat it opened: ``handler(arguments)`` returns the result."""

    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], Awaitable[Any]]
    read_only: bool = False


class _Closed:
    """The owning screen went away while a call waited for it."""


CLOSED = _Closed()


@dataclass
class _Pending:
    future: asyncio.Future
    websocket: Any


_callers: dict[tuple[str, int], dict[str, CallerTool]] = {}
_grant_callers: dict[str, dict[str, CallerTool]] = {}
_grant_calls: dict[str, list] = {}
_pending: dict[tuple[str, int, str], _Pending] = {}
_inflight: dict[tuple[str, int, str], asyncio.Future] = {}


def _ws():
    from utils.websocket import ws_manager
    return ws_manager


def _db(profile_id: str):
    from database_registry import get_database_registry
    return get_database_registry().get_database(profile_id)


# -- the tool list ------------------------------------------------------------------


def attach_caller_tools(profile_id: str, chat_id: int, tools: list[CallerTool]) -> None:
    """The caller's own tools for this chat (replacing any attached before)."""
    _callers[(profile_id, chat_id)] = {t.name: t for t in tools}


def attach_grant_tools(grant_id: str, tools: list[CallerTool]) -> None:
    """Caller tools scoped to one ephemeral forked-turn grant."""
    _grant_callers[grant_id] = {t.name: t for t in tools}
    _grant_calls[grant_id] = []


def grant_tool_calls(grant_id: str) -> list:
    """Tool calls recorded in memory for an ephemeral grant."""
    return list(_grant_calls.get(grant_id) or ())


def forget_grant(grant_id: str) -> None:
    """Drop per-grant caller tools and recorded calls when an ephemeral fork ends."""
    _grant_callers.pop(grant_id, None)
    _grant_calls.pop(grant_id, None)


def server_tools(scope: str) -> list[HostedTool]:
    from agent.v2 import tools as _registered  # noqa: F401 - registers the tools
    from agent.v2.tools_registry import get_tools_schema

    return [HostedTool(name=s["function"]["name"], description=s["function"].get("description") or "",
                       parameters=s["function"]["parameters"], host="server",
                       read_only=s["function"]["name"] in READ_ONLY)
            for s in get_tools_schema(scope) if s["function"]["name"] not in NOT_OFFERED]


def tools_for(profile_id: Optional[str], chat_id: Optional[int], scope: str,
              hidden: frozenset = frozenset()) -> list[HostedTool]:
    """Every tool a chat with this tool scope offers, with its host."""
    if scope in SERVER_SCOPES:
        found = server_tools(scope)
    else:
        from .scoped import kind

        spec = kind(scope)
        found = []
        if spec is not None:
            for schema in spec.client_tools:
                function = schema["function"]
                found.append(HostedTool(name=function["name"], description=function.get("description") or "",
                                        parameters=function["parameters"], host="client",
                                        read_only=function["name"] in spec.read_only))
        for tool in _callers.get((profile_id, chat_id), {}).values():
            found.append(HostedTool(name=tool.name, description=tool.description, parameters=tool.parameters,
                                    host="caller", read_only=tool.read_only))
    return [t for t in found if t.name not in hidden]


def for_grant(grant) -> list[HostedTool]:
    if getattr(grant, "ephemeral", False):
        found = [HostedTool(name=tool.name, description=tool.description, parameters=tool.parameters,
                            host="caller", read_only=tool.read_only)
                 for tool in _grant_callers.get(grant.grant_id, {}).values()]
        return [t for t in found if t.name not in grant.hidden]
    return tools_for(grant.profile_id, grant.chat_id, grant.tool_scope, grant.hidden)


def host_of(grant, name: str) -> Optional[str]:
    """Who runs ``name`` for this grant's chat; None when the chat offers no such tool."""
    if not getattr(grant, "ephemeral", False) and grant.tool_scope in SERVER_SCOPES:
        return "server"  # the registry and dispatch answer for unknown names, as always
    return next((t.host for t in for_grant(grant) if t.name == name), None)


# -- running a client or caller call ------------------------------------------------------


async def call(grant, tool_use_id: str, name: str, args: dict, *, host: str,
               progress: Optional[Callable[[float, Optional[str]], Awaitable[None]]] = None) -> Receipt:
    """Run one client or caller call: its tool_call item, the call, its tool_result item.

    A harness retrying the same call id while it runs waits for it; once it
    has a result, a retry gets that result. Ephemeral fork grants execute
    caller tools purely in memory without writing to the parent chat's items.
    """
    from core.profile_context import ProfileScope

    if getattr(grant, "ephemeral", False):
        with ProfileScope(grant.profile_id):
            return await _call_ephemeral(grant, tool_use_id, name, args)

    key = (grant.profile_id, grant.chat_id, tool_use_id)
    running = _inflight.get(key)
    if running is not None:
        return await asyncio.shield(running)
    done: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[key] = done
    try:
        with ProfileScope(grant.profile_id):
            receipt = await _call(grant, tool_use_id, name, args, host, progress)
        done.set_result(receipt)
        return receipt
    except BaseException:
        if not done.done():
            done.set_result(Receipt.text(STOPPED_TEXT, is_error=True))
        raise
    finally:
        _inflight.pop(key, None)


async def _call_ephemeral(grant, tool_use_id: str, name: str, args: dict) -> Receipt:
    from .scoped import ToolCallRecord

    tool = _grant_callers.get(grant.grant_id, {}).get(name)
    if tool is None:
        text = NOT_ATTACHED_TEXT
    else:
        try:
            result = await tool.handler(args)
            text = _as_text(result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a handler's failure is the call's result
            log.warning("an ephemeral caller tool failed", tool=name, error=type(exc).__name__)
            text = f"Error: {exc}"
    receipt = _receipt(text)
    records = _grant_calls.get(grant.grant_id)
    if records is not None:
        records.append(ToolCallRecord(
            tool_use_id=tool_use_id, name=name,
            arguments=args if isinstance(args, dict) else {},
            result=text, is_error=receipt.is_error,
        ))
    return receipt


async def _call(grant, tool_use_id: str, name: str, args: dict, host: str, progress) -> Receipt:
    from database import Chat, ChatItem
    from sqlalchemy import select

    from . import admission

    gate = admission.gate(grant.chat_key)
    async with _db(grant.profile_id).async_session_maker() as session:
        chat = await session.get(Chat, grant.chat_id)
        if chat is None or chat.deleted_at is not None:
            return Receipt.text(NO_CHAT_TEXT, is_error=True)
        async with gate.lock:
            prior = (await session.execute(select(ChatItem).where(
                ChatItem.chat_id == chat.id, ChatItem.item_type == "tool_result",
                ChatItem.tool_call_id == tool_use_id).limit(1))).scalar_one_or_none()
            if prior is not None:
                return _receipt(_result_text(prior.tool_result))
            if gate.fenced:
                return Receipt.text(admission.STOPPED_TEXT if gate.reason == "stop" else admission.PAUSED_TEXT,
                                    is_error=True)
            item = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name=name, tool_call_id=tool_use_id,
                            tool_args=json.dumps(args, ensure_ascii=False),
                            item_metadata=json.dumps({"tool_host": host}))
            session.add(item)
            await session.commit()
            await session.refresh(item)
        await _ws().broadcast("chat_item_created", {"chat_id": chat.id, "item": item.to_dict()})
        owner_key = (chat.scope_kind, chat.scope_key)
    try:
        if host == "client":
            text = await _client(grant, owner_key, tool_use_id, name, args, progress)
        else:
            text = await _caller(grant, name, args)
    except asyncio.CancelledError:
        await asyncio.shield(_save(grant, tool_use_id, name, STOPPED_TEXT))
        if host == "client":
            await _tell_canceled(grant, owner_key, tool_use_id)
        raise
    return await _save(grant, tool_use_id, name, text)


def _result_text(stored: Optional[str]) -> str:
    try:
        data = json.loads(stored or "")
    except (TypeError, ValueError):
        return stored or ""
    if isinstance(data, dict) and "error" in data and "tool_name" in data:
        return str(data["error"])
    return stored or ""


def _receipt(text: str) -> Receipt:
    return Receipt.text(text, is_error=text.startswith("Error"))


async def _save(grant, tool_use_id: str, name: str, text: str) -> Receipt:
    from database import ChatItem

    from .tool_calls import serialize_tool_result

    async with _db(grant.profile_id).async_session_maker() as session:
        item = ChatItem(chat_id=grant.chat_id, item_type="tool_result", tool_call_id=tool_use_id,
                        tool_result=serialize_tool_result(name, text))
        session.add(item)
        await session.commit()
        await session.refresh(item)
    await _ws().broadcast("chat_item_created", {"chat_id": grant.chat_id, "item": item.to_dict()})
    return _receipt(text)


async def _caller(grant, name: str, args: dict) -> str:
    tool = _callers.get((grant.profile_id, grant.chat_id), {}).get(name)
    if tool is None:
        return NOT_ATTACHED_TEXT
    try:
        result = await tool.handler(args)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a handler's failure is the call's result
        log.warning("a caller tool failed", tool=name, error=type(exc).__name__)
        return f"Error: {exc}"
    return _as_text(result)


def _as_text(result: Any) -> str:
    if result is None:
        return "ok"
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)


async def _client(grant, owner_key: tuple, tool_use_id: str, name: str, args: dict, progress) -> str:
    from . import scoped

    kind_name, scope_key = owner_key
    owner = scoped.owner(grant.profile_id, kind_name, scope_key)
    if owner is None:
        scoped.owner_lost(grant.profile_id, grant.chat_id)
        return CLOSED_TEXT
    key = (grant.profile_id, grant.chat_id, tool_use_id)
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _pending[key] = _Pending(future=future, websocket=owner.websocket)
    try:
        sent = await _ws().send_to(owner.websocket, "client_tool_call", {
            "chat_id": grant.chat_id, "tool_use_id": tool_use_id, "name": name, "arguments": args,
            "profile_id": grant.profile_id})
        if not sent:
            scoped.owner_lost(grant.profile_id, grant.chat_id)
            return CLOSED_TEXT
        started = time.monotonic()
        while True:
            left = CLIENT_CALL_SECONDS - (time.monotonic() - started)
            if left <= 0:
                await _tell_canceled(grant, owner_key, tool_use_id)
                return CLIENT_TIMEOUT_TEXT
            done, _ = await asyncio.wait({future}, timeout=min(PROGRESS_EVERY_SECONDS, left))
            if done:
                break
            if progress is not None:
                try:
                    await progress(time.monotonic() - started, "waiting for the editor")
                except Exception:  # noqa: BLE001 - progress is best effort
                    pass
    finally:
        _pending.pop(key, None)
    outcome = future.result()
    if outcome is CLOSED:
        return CLOSED_TEXT
    text, is_error = outcome
    if is_error and not text.startswith("Error"):
        text = f"Error: {text}"
    return text


async def _tell_canceled(grant, owner_key: tuple, tool_use_id: str) -> None:
    """The screen stops waiting on its side for a call nobody waits for any more."""
    from . import scoped

    owner = scoped.owner(grant.profile_id, *owner_key)
    if owner is None:
        return
    try:
        await _ws().send_to(owner.websocket, "client_tool_call_canceled", {
            "chat_id": grant.chat_id, "tool_use_id": tool_use_id, "profile_id": grant.profile_id})
    except Exception:  # noqa: BLE001 - best effort
        pass


def client_result(profile_id: str, chat_id: int, tool_use_id: str, result: Any, is_error: bool = False) -> bool:
    """The screen posted a call's result. False when no call waits for it (late, or never sent)."""
    pending = _pending.get((profile_id, chat_id, tool_use_id))
    if pending is None or pending.future.done():
        return False
    pending.future.set_result((_as_text(result), bool(is_error)))
    return True


def socket_gone(websocket, only: Optional[set] = None) -> list[tuple[str, int]]:
    """A screen's connection closed (or let go of ``only`` these (profile, chat) pairs): every call waiting on
    it fails. Returns the chats it was running calls for."""
    hit = []
    for (profile_id, chat_id, _tool_use_id), pending in list(_pending.items()):
        if only is not None and (profile_id, chat_id) not in only:
            continue
        if pending.websocket is websocket and not pending.future.done():
            pending.future.set_result(CLOSED)
            hit.append((profile_id, chat_id))
    return hit


def forget_chat(profile_id: str, chat_id: int) -> None:
    """The chat ended: its caller tools go and nothing waits on its screen any more."""
    _callers.pop((profile_id, chat_id), None)
    for (p, c, _t), pending in list(_pending.items()):
        if (p, c) == (profile_id, chat_id) and not pending.future.done():
            pending.future.set_result(CLOSED)


def reset() -> None:
    """Tests: forget everything held in memory."""
    _callers.clear()
    _grant_callers.clear()
    _grant_calls.clear()
    _pending.clear()
    _inflight.clear()
