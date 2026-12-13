"""Scoped chats: runtime chats that the code opening them controls.

A scoped chat is an ordinary runtime chat (actor, driver, MCP endpoint, chat
items) with a **kind** (what it is for, e.g. ``tool_screen``) and a **scope
key** chosen by its owner (the tool screen: one tool tab). Opening gets the
live chat for (profile, kind, key) or creates it.

- **Hidden**: never in chat lists, previews, search, home, project counts or
  the running list; never titled; no chat telemetry. Messages reach it only
  through its owner (the chat routes' own message route refuses it).
- **Ending**: the owner ends it (``end``), or it ends after the kind's idle
  time (``sweep``, at startup and then hourly). Ending is a chat deletion:
  the actor ends, the chat is soft-deleted, its vendor session files go and
  its tokens are revoked.
- **Slot and instructions**: each kind names the settings role whose slot runs
  it (the tool screen: the Fast slot, ``tool_assistant``, project override
  honored) and its system prompt.
- **Tools** (``hosts``): a kind's tools run in the app screen that owns the
  chat (claimed over the WebSocket for its key) and/or in the backend code that
  opened it (caller tools). A kind with screen tools needs its owner: without
  one, a turn doesn't start; when the owner goes away mid-turn, the turn stops.
- **Context**: each message carries the owner's current state (the editor for
  the tool screen) in its input; it goes out as the turn's context block.
- **Never a replay**: a session that can't be resumed (none yet, lost, or the
  slot's model changed) starts from one short self-contained message (the
  kind's seed line, plus the context block and the new message). The owner can
  also start afresh on purpose with a seed of its own (``fresh_start``).
- **Turns from code**: ``run_turn`` sends a message as the owner and returns the
  finished turn (its final text and the tool calls it made). Owner work goes in
  a turn of its own, after any message a person already sent.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from core.logging import get_logger

log = get_logger(__name__)

IDLE_SECONDS = 24 * 3600.0
SWEEP_EVERY_SECONDS = 3600.0
RUN_TURN_SECONDS = 600.0
DEFAULT_SEED = ("We've been working together in this conversation before; that session isn't available any "
                "more, so this message carries what you need. Pick up from here.")
NO_OWNER_TEXT = "The screen this assistant works in isn't open. Open it and try again."


@dataclass(frozen=True)
class Kind:
    """What a scoped chat is for: its slot, instructions, tools and how its owner's state is told."""

    name: str
    role: str  # the settings role whose slot runs it ("tool_assistant": the Fast slot)
    system_prompt: Callable[[], str]
    client_tools: tuple = ()  # function schemas the owning screen runs
    read_only: frozenset = frozenset()  # tools that only read (run side by side)
    context: Optional[Callable[[dict], str]] = None  # the owner's state on a message -> context block text
    seed: str = DEFAULT_SEED  # the first line of a new session on a chat with history
    idle_seconds: float = IDLE_SECONDS
    thinking: bool = False
    max_steps: Optional[int] = None  # model requests per turn (in process) / turns (Claude)
    correlation: str = "main"  # the agent context its model requests carry (llm_correlation.AGENT_CONTEXTS)
    on_turn: Optional[Callable[["TurnOutcome"], None]] = None  # telemetry for a finished turn
    abort_on_end: bool = False  # abort in-flight open_chat if end_key/end fires before completion
    temperature: Optional[float] = None  # default sampling temperature for parent turns (None = provider default)

    @property
    def needs_owner(self) -> bool:
        return bool(self.client_tools)


@dataclass
class ToolCallRecord:
    tool_use_id: str
    name: str
    arguments: dict
    result: Optional[str]
    is_error: bool


@dataclass
class TurnResult:
    """A finished turn as its owner sees it."""

    chat_id: int
    outcome: str  # "completed" | "canceled" | "error"
    text: str = ""
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    error: Optional[str] = None
    error_code: Optional[str] = None
    refused: bool = False
    forked: bool = False
    driver: Optional[str] = None
    model: Optional[str] = None
    fork_mode: Optional[str] = None
    fork_reason: Optional[str] = None
    parent_turn_count: Optional[int] = None
    parent_anchor_item_id: Optional[int] = None
    vendor_session_id: Optional[str] = None
    user_item_id: Optional[int] = None
    user_item_ids: tuple[int, ...] = ()
    dropped_user_item_ids: tuple[int, ...] = ()
    usage: Optional[dict[str, Any]] = None


@dataclass
class TurnOutcome:
    """What a kind's ``on_turn`` hook is told."""

    kind: str
    result: TurnResult
    duration_ms: int
    llm_config: Any = None


class TurnFailed(Exception):
    def __init__(self, result: TurnResult) -> None:
        super().__init__(result.error or result.outcome)
        self.result = result


class StillRunning(Exception):
    """The chat's turn didn't stop, so it couldn't end (it stays live; the sweep tries again)."""


class NoOwner(Exception):
    """A kind with screen tools has no screen open for this key."""


@dataclass
class Owner:
    websocket: Any


_kinds: dict[str, Kind] = {}
_owners: dict[tuple[str, str, str], Owner] = {}
_waiters: dict[tuple[str, int], asyncio.Future] = {}  # (profile, input id) -> the owner's awaited turn
_owner_gone: set[tuple[str, int]] = set()  # chats whose running turn stopped because the screen went away
# One lock per scope key, never pruned (keys are few): pruning on release let a third caller take a
# fresh lock while a waiter on the old one resumed.
_open_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
_scope_end_revs: dict[tuple[str, str, str], int] = {}
_recovering_chats: set[tuple[str, int]] = set()
_builtins_loaded = False
_turn_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "scoped_turn_trace_id",
    default=None,
)


@contextlib.contextmanager
def with_turn_trace_id(trace_id: str):
    """Attach a per-call correlation ID to the ``user_message`` row written by ``post_message``."""
    token = _turn_trace_id.set(trace_id)
    try:
        yield
    finally:
        _turn_trace_id.reset(token)


def _db(profile_id: str):
    from database_registry import get_database_registry
    return get_database_registry().get_database(profile_id)


def _ws():
    from utils.websocket import ws_manager
    return ws_manager


# -- kinds ---------------------------------------------------------------------------------


def register(spec: Kind) -> None:
    from .hosts import SERVER_SCOPES

    if spec.name in SERVER_SCOPES:
        raise ValueError(f"{spec.name!r} is a server tool scope")
    _kinds[spec.name] = spec


def kind(name: Optional[str]) -> Optional[Kind]:
    global _builtins_loaded
    if not _builtins_loaded:
        _builtins_loaded = True
        import prompt_assistant  # noqa: F401 - registers the tool screen's kind
        import skill_conversation  # noqa: F401 - registers the skill editor
        import prompt_programs.session  # noqa: F401 - registers the fluent session kind
    return _kinds.get(name) if name else None


def kind_of(chat) -> Optional[Kind]:
    return kind(getattr(chat, "scope_kind", None))


def _state(chat) -> dict:
    try:
        data = json.loads(chat.scope_state or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def history_floor(chat) -> int:
    """Items at or before this id belong to sessions before the last fresh start (0: none)."""
    return int(_state(chat).get("floor") or 0)


# -- owners (the screen that runs a kind's tools) ------------------------------------------------


def claim(profile_id: str, kind_name: str, scope_key: str, websocket) -> Optional[Owner]:
    """This connection owns the key from now on. Returns the owner it replaced, if another one."""
    key = (profile_id, kind_name, scope_key)
    previous = _owners.get(key)
    _owners[key] = Owner(websocket=websocket)
    return previous if previous is not None and previous.websocket is not websocket else None


def release(profile_id: str, kind_name: str, scope_key: str, websocket) -> bool:
    key = (profile_id, kind_name, scope_key)
    current = _owners.get(key)
    if current is None or current.websocket is not websocket:
        return False
    del _owners[key]
    return True


def owner(profile_id: str, kind_name: Optional[str], scope_key: Optional[str]) -> Optional[Owner]:
    if not kind_name or scope_key is None:
        return None
    return _owners.get((profile_id, kind_name, scope_key))


def has_owner(profile_id: str, chat) -> bool:
    return owner(profile_id, chat.scope_kind, chat.scope_key) is not None


def owner_lost(profile_id: str, chat_id: int) -> None:
    """A screen tool found no screen: the turn stops (in the background, not inside the call)."""
    asyncio.get_running_loop().create_task(_stop(profile_id, chat_id))


async def _stop(profile_id: str, chat_id: int) -> None:
    """The screen went away: a running turn stops and is reported as owner loss. An idle chat is left as it is
    (no marker waits to mislabel a later Stop)."""
    from .actor import actors

    found = actors.existing(profile_id, chat_id)
    if found is None or not found.running:
        return
    _owner_gone.add((profile_id, chat_id))
    try:
        await found.stop(keep_generating=False, stop_marker=False)
    except Exception:  # noqa: BLE001 - logged; the turn ends on its own otherwise
        log.exception("couldn't stop a scoped chat whose screen went away", chat=chat_id)


async def connection_closed(websocket) -> None:
    """A WebSocket went away: its keys have no owner, waiting calls fail and their turns stop."""
    from .hosts import socket_gone

    released = [key for key, found in _owners.items() if found.websocket is websocket]
    for key in released:
        del _owners[key]
    hit = set(socket_gone(websocket))
    for key in released:
        chat_id = await _owned_chat(*key)
        if chat_id is not None:
            hit.add((key[0], chat_id))
    for profile_id, chat_id in hit:
        await _stop(profile_id, chat_id)


async def release_owner(profile_id: str, kind_name: str, scope_key: str, websocket) -> bool:
    """The screen let go of this key (its editor unmounted) while its socket stays open: as if it closed,
    for this key only. Calls waiting on it fail and the chat's turn stops."""
    from .hosts import socket_gone

    if not release(profile_id, kind_name, scope_key, websocket):
        return False
    chat_id = await _owned_chat(profile_id, kind_name, scope_key)
    if chat_id is not None:
        socket_gone(websocket, only={(profile_id, chat_id)})
        await _stop(profile_id, chat_id)
    return True


async def _owned_chat(profile_id: str, kind_name: str, scope_key: str) -> Optional[int]:
    """The live chat of a key whose kind runs tools in its screen, or None."""
    spec = kind(kind_name)
    if spec is None or not spec.needs_owner:
        return None
    try:
        async with _db(profile_id).async_session_maker() as session:
            chat = await find(session, kind_name, scope_key)
    except Exception:  # noqa: BLE001 - the profile may be gone
        log.warning("couldn't look up a scoped chat for a released screen")
        return None
    return chat.id if chat is not None else None


# -- lifecycle ---------------------------------------------------------------------------------


async def find(session, kind_name: str, scope_key: str):
    from sqlalchemy import select

    from database import Chat

    return (await session.execute(select(Chat).where(
        Chat.scope_kind == kind_name, Chat.scope_key == scope_key, Chat.deleted_at.is_(None))
        .order_by(Chat.id.desc()).limit(1))).scalar_one_or_none()


class ScopeEnded(LookupError):
    """Raised by ``open_chat`` for ``abort_on_end=True`` kinds when the scope ended while opening."""


_open_start_rev: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "_scoped_open_start_rev", default=None,
)


async def open_chat(profile_id: str, kind_name: str, scope_key: str, *, project_id: Optional[int] = None,
               caller_tools: Optional[list] = None) -> int:
    """The live chat for (profile, kind, key), created when there's none. Returns its id.

    A chat opened for another project than the one asked for ends, and a new
    one starts (the key's project changed). ``caller_tools`` are this caller's
    own tools for the chat (``hosts.CallerTool``), kept in memory. For kinds
    with ``abort_on_end=True``, an ``end_key``/``end`` teardown observed after
    this call began aborts opening (cleaning up any newly committed row) and
    raises :class:`ScopeEnded` rather than leaving a live chat behind.
    """
    spec = kind(kind_name)
    if spec is None:
        raise ValueError(f"unknown scoped chat kind {kind_name!r}")
    key = (profile_id, kind_name, scope_key)
    start_rev = _scope_end_revs.get(key, 0)
    lock = _open_locks.setdefault(key, asyncio.Lock())
    # One get-or-create per key at a time: concurrent first messages never open two chats.
    async with lock:
        token = _open_start_rev.set(start_rev)
        try:
            return await _open_chat(profile_id, kind_name, scope_key, project_id, caller_tools)
        finally:
            _open_start_rev.reset(token)


async def _open_chat(profile_id: str, kind_name: str, scope_key: str, project_id: Optional[int],
                     caller_tools: Optional[list]) -> int:
    from database import Chat

    spec = kind(kind_name)
    abort_on_end = bool(spec and spec.abort_on_end)
    rev_key = (profile_id, kind_name, scope_key)
    start_rev = _open_start_rev.get()
    if start_rev is None:
        start_rev = _scope_end_revs.get(rev_key, 0)
    if abort_on_end and _scope_end_revs.get(rev_key, 0) != start_rev:
        raise ScopeEnded(f"scoped chat {kind_name}:{scope_key} ended before open")
    while True:
        rev = _scope_end_revs.get(rev_key, 0)
        async with _db(profile_id).async_session_maker() as session:
            chat = await find(session, kind_name, scope_key)
            stale = chat.id if chat is not None and chat.project_id != project_id else None
            found_id = chat.id if chat is not None else None
        if abort_on_end and _scope_end_revs.get(rev_key, 0) != start_rev:
            raise ScopeEnded(f"scoped chat {kind_name}:{scope_key} ended during lookup")
        if stale is not None:
            token = (profile_id, stale)
            _recovering_chats.add(token)
            try:
                await end(profile_id, stale)
            finally:
                _recovering_chats.discard(token)
            if abort_on_end and _scope_end_revs.get(rev_key, 0) != start_rev:
                raise ScopeEnded(f"scoped chat {kind_name}:{scope_key} ended during rollover")
            found_id = None
            break
        if _scope_end_revs.get(rev_key, 0) == rev:
            break
    if found_id is None:
        if abort_on_end and _scope_end_revs.get(rev_key, 0) != start_rev:
            raise ScopeEnded(f"scoped chat {kind_name}:{scope_key} ended before create")
        async with _db(profile_id).async_session_maker() as session:
            chat = Chat(name="", scope_kind=kind_name, scope_key=scope_key, project_id=project_id,
                        scope_touched_at=datetime.utcnow())
            session.add(chat)
            await session.commit()
            chat_id = chat.id
        if abort_on_end and _scope_end_revs.get(rev_key, 0) != start_rev:
            try:
                await end(profile_id, chat_id)
            except StillRunning:
                pass
            raise ScopeEnded(f"scoped chat {kind_name}:{scope_key} ended during create")
    else:
        chat_id = found_id
    if caller_tools is not None:
        from .hosts import attach_caller_tools
        attach_caller_tools(profile_id, chat_id, list(caller_tools))
    from .actor import actors
    actors.get(profile_id, chat_id).scope_kind = kind_name
    return chat_id


async def chat_for(profile_id: str, kind_name: str, scope_key: str) -> Optional[int]:
    rev_key = (profile_id, kind_name, scope_key)
    while True:
        rev = _scope_end_revs.get(rev_key, 0)
        async with _db(profile_id).async_session_maker() as session:
            chat = await find(session, kind_name, scope_key)
            chat_id = chat.id if chat is not None else None
        if _scope_end_revs.get(rev_key, 0) == rev:
            return chat_id


async def end(profile_id: str, chat_id: int) -> bool:
    """The owner is done with the chat (or it went idle): it ends like a deleted chat. False if it wasn't live.

    Raises :class:`StillRunning` when its turn didn't stop: the chat is still live.

    The actor stops and ends, the chat is soft-deleted, its vendor session
    files are removed (Antigravity's conversations once this commits) and its
    tokens revoked. Calls still waiting on the screen fail; owner turns still
    awaited fail.
    """
    from core.profile_context import ProfileScope
    from database import Chat

    from .chats import after_deleted, end_actors, forget_chats
    from .hosts import forget_chat

    with ProfileScope(profile_id):
        if await end_actors([chat_id], profile_id):
            log.warning("a scoped chat's turn didn't stop; it ends at the next sweep", chat=chat_id)
            raise StillRunning(chat_id)
        async with _db(profile_id).async_session_maker() as session:
            chat = await session.get(Chat, chat_id)
            if chat is None or chat.scope_kind is None:
                return False
            live = chat.deleted_at is None
            kind_name, scope_key = chat.scope_kind, chat.scope_key
            if live:
                chat.deleted_at = datetime.utcnow()
            await forget_chats(session, [chat_id], profile_id)
            await session.commit()
        if live and scope_key is not None and (profile_id, chat_id) not in _recovering_chats:
            rev_key = (profile_id, kind_name, scope_key)
            _scope_end_revs[rev_key] = _scope_end_revs.get(rev_key, 0) + 1
        await after_deleted([chat_id], profile_id)
        forget_chat(profile_id, chat_id)
        _owner_gone.discard((profile_id, chat_id))
        for (p, input_id), waiter in list(_waiters.items()):
            if p == profile_id and not waiter.done() and await _input_chat(profile_id, input_id) == chat_id:
                waiter.set_exception(TurnFailed(TurnResult(chat_id=chat_id, outcome="canceled",
                                                           error="The chat ended.", error_code="ended")))
        if live:
            await _ws().broadcast("scoped_chat_ended", {"chat_id": chat_id, "kind": kind_name,
                                                        "scope_key": scope_key})
        return live


async def end_key(profile_id: str, kind_name: str, scope_key: str) -> bool:
    rev_key = (profile_id, kind_name, scope_key)
    _scope_end_revs[rev_key] = _scope_end_revs.get(rev_key, 0) + 1
    chat_id = await chat_for(profile_id, kind_name, scope_key)
    return await end(profile_id, chat_id) if chat_id is not None else False


async def _input_chat(profile_id: str, input_id: int) -> Optional[int]:
    from database import RuntimeInput

    async with _db(profile_id).async_session_maker() as session:
        row = await session.get(RuntimeInput, input_id)
        return row.chat_id if row is not None else None


async def fresh_start(profile_id: str, chat_id: int, seed: str) -> None:
    """The next turn starts a new vendor session whose first message is ``seed`` (with the context block and
    the new message), never the conversation so far. In process, the history starts over there too."""
    from database import Chat

    async with _db(profile_id).async_session_maker() as session:
        chat = await session.get(Chat, chat_id)
        if chat is None or chat.scope_kind is None:
            raise ValueError("not a scoped chat")
        state = _state(chat)
        state.update(fresh=True, seed=seed)
        chat.scope_state = json.dumps(state)
        await session.commit()


async def before_session(actor, session, chat, route, batch: list) -> Optional[str]:
    """For a scoped chat's turn, before its session is attached. Returns the owner's seed for a fresh start.

    A fresh start (or a change of the slot's model) retires the vendor
    session so this turn opens a new one; its files stay recorded, so ending
    the chat still removes them. In process, a fresh start moves the history's
    floor to here.
    """
    from sqlalchemy import func, select

    from database import ChatItem, RuntimeSession

    state = _state(chat)
    seed = None
    fresh = bool(state.get("fresh"))
    if fresh:
        seed = state.get("seed") or None
        first = min((r.source_item_id for r in batch if r.source_item_id), default=None)
        if first is not None:
            floor = first - 1
        else:
            floor = int(await session.scalar(select(func.coalesce(func.max(ChatItem.id), 0))
                                              .where(ChatItem.chat_id == chat.id)) or 0)
        chat.scope_state = json.dumps({"floor": floor})
    from .drivers.acp import DRIVER as ACP_DRIVER
    driver = {"claude": "claude", "antigravity": ACP_DRIVER}.get(route.kind)
    rows = (await session.execute(select(RuntimeSession).where(
        RuntimeSession.chat_id == chat.id, RuntimeSession.state == "active",
        RuntimeSession.deleted_at.is_(None)))).scalars().all()
    retired = False
    for row in rows:
        if fresh or (row.driver == driver and row.model and row.model != route.model_id):
            row.state = "stale"
            retired = True
    await session.commit()
    if retired or fresh:
        await actor.close()
    return seed


# -- messages and turns --------------------------------------------------------------------------


async def post_message(profile_id: str, chat_id: int, text: str, *, model_text: Optional[str] = None,
                       context: Optional[dict] = None, owner_turn: bool = False):
    """A message into the chat: a person's (``user``), or the owner's own work (``owner``). Returns (item, input id).

    ``model_text`` is what the model reads for it, when that differs from
    what was typed (the tool screen puts the user's hand edits before it).
    ``context`` is the owner's state as of this message; it goes out as the
    turn's context block.
    """
    from database import Chat, ChatItem

    from . import inputs
    from .actor import actors

    async with _db(profile_id).async_session_maker() as session:
        chat = await session.get(Chat, chat_id)
        if chat is None or chat.deleted_at is not None or chat.scope_kind is None:
            raise LookupError("no such scoped chat")
        meta: dict = {"user_text": text} if model_text is not None and model_text != text else {}
        if owner_turn:
            meta["owner_turn"] = True
        trace_id = _turn_trace_id.get()
        if trace_id:
            meta["trace_call_id"] = trace_id
        item = ChatItem(chat_id=chat_id, item_type="user_message", message_text=model_text or text,
                        item_metadata=json.dumps(meta) if meta else None)
        session.add(item)
        await session.flush()
        kind_name = "owner" if owner_turn else "user"
        uid = f"owner-{uuid.uuid4().hex}" if owner_turn else f"item-{item.id}"
        row = inputs.new(chat_id, kind_name, uid, {"context": context} if context else {}, source_item_id=item.id)
        session.add(row)
        chat.scope_touched_at = datetime.utcnow()
        await session.commit()
        await session.refresh(item)
        input_id = row.id
        chat_kind = chat.scope_kind
    await _ws().broadcast("chat_item_created", {"chat_id": chat_id, "item": item.to_dict()}, profile_id=profile_id)
    found = actors.get(profile_id, chat_id)
    found.scope_kind = chat_kind
    return item, input_id


async def run_turn(profile_id: str, chat_id: int, text: str, *, context: Optional[dict] = None,
                   timeout: float = RUN_TURN_SECONDS) -> TurnResult:
    """Send a message as the owner and wait for its turn: final text and the tool calls made.

    It runs as a turn of its own, after any message a person already sent.
    Raises :class:`TurnFailed` when the turn stops or fails (the message is
    not retried), and :class:`NoOwner` when the kind needs its screen and
    none is open.
    """
    from .actor import actors

    async with _db(profile_id).async_session_maker() as session:
        from database import Chat
        chat = await session.get(Chat, chat_id)
        if chat is None or chat.deleted_at is not None or chat.scope_kind is None:
            raise LookupError("no such scoped chat")
        spec = kind_of(chat)
        if spec is not None and spec.needs_owner and not has_owner(profile_id, chat):
            raise NoOwner(NO_OWNER_TEXT)
    _item, input_id = await post_message(profile_id, chat_id, text, context=context, owner_turn=True)
    waiter: asyncio.Future = asyncio.get_running_loop().create_future()
    _waiters[(profile_id, input_id)] = waiter
    actors.get(profile_id, chat_id).signal()
    try:
        res = await asyncio.wait_for(asyncio.shield(waiter), timeout)
        if res.user_item_id is None and isinstance(_item.id, int):
            res.user_item_id = _item.id
        return res
    except TurnFailed as exc:
        if exc.result.user_item_id is None and isinstance(_item.id, int):
            exc.result.user_item_id = _item.id
        raise
    finally:
        _waiters.pop((profile_id, input_id), None)


async def run_forked_turn(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    context: Optional[Any] = None,
    images: Optional[list[dict]] = None,
    caller_tools: Optional[list] = None,
    system_prompt: Optional[str] = None,
    max_steps: Optional[int] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    include_parent_history: bool = True,
    timeout: float = RUN_TURN_SECONDS,
) -> TurnResult:
    """Run an ephemeral, isolated single-turn fork off ``parent_chat_id`` without mutating parent history."""
    from . import forks

    return await forks.run_forked_turn(
        profile_id, parent_chat_id, text,
        context=context, images=images, caller_tools=caller_tools,
        system_prompt=system_prompt, max_steps=max_steps, thinking=thinking,
        max_tokens=max_tokens, temperature=temperature,
        include_parent_history=include_parent_history,
        timeout=timeout,
    )


async def stream_forked_turn(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    system_prompt: Optional[str] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    meta_out: Optional[dict] = None,
):
    """Stream text deltas for an isolated, tool-free single-turn fork off ``parent_chat_id``."""
    from . import forks

    async with contextlib.aclosing(
        forks.stream_forked_turn(
            profile_id, parent_chat_id, text,
            system_prompt=system_prompt, thinking=thinking,
            max_tokens=max_tokens, temperature=temperature,
            meta_out=meta_out,
        )
    ) as stream:
        async for delta in stream:
            yield delta


async def stream_persistent_fork(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    system_prompt: Optional[str] = None,
    resume_fork_id: Optional[str] = None,
    fork_state: Optional[dict] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    meta_out: Optional[dict] = None,
    allow_whole_fallback: bool = True,
):
    """Stream text deltas for a persistent, resumable fork off ``parent_chat_id``."""
    from . import forks

    async with contextlib.aclosing(
        forks.stream_persistent_fork(
            profile_id, parent_chat_id, text,
            system_prompt=system_prompt,
            resume_fork_id=resume_fork_id,
            fork_state=fork_state,
            thinking=thinking,
            max_tokens=max_tokens,
            temperature=temperature,
            meta_out=meta_out,
            allow_whole_fallback=allow_whole_fallback,
        )
    ) as stream:
        async for delta in stream:
            yield delta


async def cleanup_persistent_fork(cleanup_meta: Optional[dict]) -> None:
    """Remove persisted vendor artifacts for a retired child fork."""
    from . import forks

    await forks.cleanup_persistent_fork(cleanup_meta)


def blocked(profile_id: str, chat) -> Optional[str]:
    """Why a turn of this scoped chat can't start now, or None."""
    spec = kind_of(chat)
    if spec is not None and spec.needs_owner and not has_owner(profile_id, chat):
        return NO_OWNER_TEXT
    return None


def context_text(spec: Kind, rows: list) -> str:
    """The owner's state from the newest input in the batch that carries one, as the kind writes it."""
    from . import inputs

    if spec.context is None:
        return ""
    for row in reversed(rows):
        state = inputs.payload(row).get("context")
        if isinstance(state, dict):
            return spec.context(state)
    return ""


async def turn_over(actor, turn) -> None:
    """A scoped chat's turn ended: the owner hears how (``scoped_turn_ended``), awaited owner turns get their
    result, and a turn that didn't complete leaves nothing queued to run later on its own."""
    from sqlalchemy import select, update

    from database import Chat, ChatItem, RuntimeInput

    profile_id, chat_id = actor.profile_id, actor.chat_id
    spec = kind(actor.scope_kind)
    gone = (profile_id, chat_id) in _owner_gone
    _owner_gone.discard((profile_id, chat_id))
    error = getattr(turn, "error", None) or getattr(turn.projection, "error", None)
    if turn.blocked:
        outcome, message, code = "error", turn.blocked, "no_owner"
    elif turn.stopped:
        outcome, message, code = "canceled", (NO_OWNER_TEXT if gone else None), ("owner_gone" if gone else None)
    elif error is not None:
        outcome, message, code = "error", error.message, error.error_type
    else:
        outcome, message, code = "completed", None, None
    route = getattr(actor, "route", None)
    driver_name = getattr(route, "kind", None) if route is not None else None
    model_name = (
        getattr(route, "model_slug", None) or getattr(route, "model_id", None)
    ) if route is not None else None
    usage_meta: Optional[dict[str, Any]] = None
    proj = getattr(turn, "projection", None)
    proj_usage = getattr(proj, "usage", None)
    if proj_usage is not None and hasattr(proj_usage, "metadata"):
        try:
            usage_meta = proj_usage.metadata()
        except Exception:  # noqa: BLE001
            usage_meta = None
    cfg_window = getattr(getattr(actor.session, "last_config", None), "max_context_tokens", None)
    if isinstance(cfg_window, int) and cfg_window > 0:
        if usage_meta is None:
            usage_meta = {"context_window": cfg_window}
        elif not usage_meta.get("context_window"):
            usage_meta["context_window"] = cfg_window
    async with _db(profile_id).async_session_maker() as session:
        rows = (await session.execute(select(RuntimeInput).where(RuntimeInput.id.in_(turn.input_ids))
                                      .order_by(RuntimeInput.id))).scalars().all()
        source_ids = [r.source_item_id for r in rows if isinstance(r.source_item_id, int)]
        first = min(source_ids, default=None)
        result = TurnResult(
            chat_id=chat_id, outcome=outcome, error=message, error_code=code,
            driver=driver_name, model=model_name, user_item_id=first, usage=usage_meta,
        )
        if first is not None:
            # What this turn wrote: after its own message, and after the chat's last item when it started
            # (a turn queued behind another must not collect that one's later calls or reply).
            after = max(first, turn.item_floor or 0)
            items = (await session.execute(select(ChatItem).where(
                ChatItem.chat_id == chat_id, ChatItem.id > after).order_by(ChatItem.id))).scalars().all()
            _collect(result, items)
        dropped: list[int] = []
        dropped_source_ids: list[int] = []
        if outcome != "completed":
            # Nothing of a stopped or failed turn runs later by itself (what it held, and what queued
            # behind it): the owner decides. A dropped message stays out of the history too.
            dropped_rows = (await session.execute(select(RuntimeInput.id, RuntimeInput.source_item_id).where(
                RuntimeInput.chat_id == chat_id, RuntimeInput.state.in_(("held", "queued")),
                RuntimeInput.deleted_at.is_(None)))).all()
            dropped = [r[0] for r in dropped_rows]
            dropped_source_ids = [r[1] for r in dropped_rows if isinstance(r[1], int)]
            if dropped:
                await session.execute(update(RuntimeInput).where(RuntimeInput.id.in_(dropped))
                                      .values(state="dropped").execution_options(synchronize_session=False))
        result.user_item_ids = tuple(dict.fromkeys(source_ids))
        result.dropped_user_item_ids = tuple(dict.fromkeys(dropped_source_ids))
        chat = await session.get(Chat, chat_id)
        if chat is not None:
            chat.scope_touched_at = datetime.utcnow()
        await session.commit()
        scope_key = chat.scope_key if chat is not None else None
    if outcome == "completed" and not result.tool_calls and result.text:
        from refusal_detection import is_refusal
        result.refused = bool(is_refusal(result.text))
    for input_id in [*turn.input_ids, *dropped]:
        waiter = _waiters.get((profile_id, input_id))
        if waiter is None or waiter.done():
            continue
        if outcome == "completed" and input_id in turn.input_ids:
            waiter.set_result(result)
        else:
            failed = result if input_id in turn.input_ids else TurnResult(
                chat_id=chat_id, outcome="canceled", error="Not run: the turn before it stopped.",
                error_code="not_run")
            waiter.set_exception(TurnFailed(failed))
    await _ws().broadcast("scoped_turn_ended", {
        "chat_id": chat_id, "kind": actor.scope_kind, "scope_key": scope_key, "outcome": outcome,
        "text": result.text, "refused": result.refused, "tool_calls": len(result.tool_calls),
        "error": message, "error_code": code})
    if spec is not None and spec.on_turn is not None:
        try:
            spec.on_turn(TurnOutcome(kind=spec.name, result=result,
                                     duration_ms=int((time.monotonic() - turn.started) * 1000),
                                     llm_config=getattr(actor.session, "last_config", None)))
        except Exception:  # noqa: BLE001 - telemetry never affects a turn
            pass


def _collect(result: TurnResult, items: list) -> None:
    results = {i.tool_call_id: i for i in items if i.item_type == "tool_result"}
    for item in items:
        if item.item_type == "tool_call":
            try:
                args = json.loads(item.tool_args or "{}")
            except (TypeError, ValueError):
                args = {}
            done = results.get(item.tool_call_id)
            text = None
            if done is not None:
                from .hosts import _result_text
                text = _result_text(done.tool_result)
            result.tool_calls.append(ToolCallRecord(
                tool_use_id=item.tool_call_id or "", name=item.tool_name or "",
                arguments=args if isinstance(args, dict) else {}, result=text,
                is_error=bool(text and text.startswith("Error"))))
        elif item.item_type == "assistant_message" and (item.message_text or "").strip():
            result.text = item.message_text


# -- expiry ----------------------------------------------------------------------------------


async def sweep(now: Optional[datetime] = None) -> list[tuple[str, int]]:
    """End scoped chats idle past their kind's time, and finish removing ended ones' session files.

    Returns the chats it ended.
    """
    from sqlalchemy import select

    from core.profile_context import ProfileScope
    from database import Chat, RuntimeSession
    from database_registry import get_database_registry

    now = now or datetime.utcnow()
    ended: list[tuple[str, int]] = []
    for profile in get_database_registry().list_profiles():
        profile_id = profile["id"]
        with ProfileScope(profile_id):
            async with _db(profile_id).async_session_maker() as session:
                live = (await session.execute(select(Chat).where(
                    Chat.scope_kind.is_not(None), Chat.deleted_at.is_(None)))).scalars().all()
                due = []
                for chat in live:
                    spec = kind(chat.scope_kind)
                    idle = spec.idle_seconds if spec is not None else IDLE_SECONDS
                    if (chat.scope_touched_at or chat.created_at) <= now - timedelta(seconds=idle):
                        due.append(chat.id)
                leftover = sorted(set((await session.execute(select(RuntimeSession.chat_id).join(
                    Chat, Chat.id == RuntimeSession.chat_id).where(
                    Chat.scope_kind.is_not(None), Chat.deleted_at.is_not(None),
                    RuntimeSession.state.in_(("active", "stale"))))).scalars().all()))
            for chat_id in due:
                try:
                    if await end(profile_id, chat_id):
                        ended.append((profile_id, chat_id))
                except Exception:  # noqa: BLE001 - tried again next sweep
                    log.exception("couldn't end an idle scoped chat", chat=chat_id)
            for chat_id in leftover:
                try:
                    await end(profile_id, chat_id)  # already deleted: only its session files go
                except Exception:  # noqa: BLE001
                    log.exception("couldn't remove an ended scoped chat's sessions", chat=chat_id)
    return ended


async def run_sweeper() -> None:
    """At startup and then every hour (a background task of the backend)."""
    while True:
        try:
            await sweep()
        except Exception:  # noqa: BLE001 - tried again next time
            log.exception("sweeping scoped chats failed")
        await asyncio.sleep(SWEEP_EVERY_SECONDS)


async def settle_at_startup(session) -> None:
    """Owner turns the last process was running or about to run: whoever awaited them is gone."""
    from sqlalchemy import update

    from database import RuntimeInput

    await session.execute(update(RuntimeInput).where(
        RuntimeInput.kind == "owner", RuntimeInput.state.in_(("queued", "sent", "held")))
        .values(state="dropped"))
    await session.commit()


def reset() -> None:
    """Tests: forget owners and waiters held in memory."""
    from .hosts import reset as reset_hosts

    _owners.clear()
    _waiters.clear()
    _open_locks.clear()
    _scope_end_revs.clear()
    _recovering_chats.clear()
    _owner_gone.clear()
    reset_hosts()
