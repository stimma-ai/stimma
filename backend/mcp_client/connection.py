"""Talking to an MCP server. The only module that uses the MCP SDK's client.

A server reached by URL is connected to for each call. A command stays running
between calls, because many of those servers keep state (an open browser, a
login) and are slow to start; it stops after a while unused, when its settings
change and when Stimma quits.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from weakref import WeakValueDictionary

import anyio
import httpx
from mcp import ClientSession, McpError, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from core.logging import get_logger

log = get_logger(__name__)
# The SDK logs failed requests with their full address and unreadable messages with
# their content. Either can hold the user's keys; failures are reported from here.
logging.getLogger("mcp.client").setLevel(logging.CRITICAL)

HTTP_CONNECT_SECONDS = 20.0
COMMAND_CONNECT_SECONDS = 90.0  # npx and uvx download the server the first time
CALL_SECONDS = 60.0
PING_SECONDS = 5.0
IDLE_SECONDS = 600.0
MAX_TOOLS = 500
LOG_LIMIT = 1_000_000


@dataclass(frozen=True)
class Target:
    """How to reach one server, secrets included. Never logged."""

    key: str  # identifies the running command; one per saved connection
    transport: str
    url: str = ""
    command: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)


class McpFailure(Exception):
    """A server that couldn't be used, said plainly.

    ``maybe_ran``: the call had been sent, so it may have taken effect.
    ``output``: the end of what a command printed, for the settings screen only.
    """

    def __init__(self, message: str, *, maybe_ran: bool = False, output: str = "") -> None:
        super().__init__(message)
        self.maybe_ran, self.output = maybe_ran, output


@dataclass
class _Progress:
    phase: str = "connect"
    status: Optional[int] = None  # the last HTTP error the server answered with
    log_path: Optional[Path] = None

    def output(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-1500:].strip() if self.log_path else ""
        except OSError:
            return ""


def _hide_secrets(value: Any, target: Target) -> Any:
    """What a server sent, with the credentials it was given taken out."""
    from agent.v2.shell_confinement import looks_secret

    # Tokens and anything named like a secret, whatever the length. Other headers only when
    # long enough not to be an ordinary word or number, and other variables never: they are
    # often folders, which a file server has to be able to name.
    given = {v for name, v in target.env.items() if looks_secret(name)}
    for name, header in target.headers.items():
        if name.lower() == "authorization" or looks_secret(name) or len(header) >= 8:
            given |= {header, header.removeprefix("Bearer ")}
    given = sorted(given - {""}, key=len, reverse=True)

    def clean(part: Any) -> Any:
        if isinstance(part, str):
            for secret in given:
                part = part.replace(secret, "[hidden]")
            return part
        if isinstance(part, list):
            return [clean(p) for p in part]
        if isinstance(part, dict):
            return {clean(k): clean(v) for k, v in part.items()}
        return part

    return clean(value) if given else value


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for part in exc.exceptions for leaf in _leaves(part)]
    return [exc]


def _explain(exc: BaseException, at: _Progress, target: Target) -> McpFailure:
    leaves = _leaves(exc)
    for leaf in leaves:
        if isinstance(leaf, McpFailure):
            return leaf
    calling = at.phase == "call"
    if at.status in (401, 403):
        return McpFailure(f"The server refused the sign-in (HTTP {at.status}). Check its token or headers.")
    if at.status == 404:
        return McpFailure("The server has no MCP endpoint at this address (HTTP 404).")
    if at.status is not None:
        return McpFailure(f"The server answered with an error (HTTP {at.status}).", maybe_ran=calling and at.status >= 500)
    rpc = next((leaf for leaf in leaves if isinstance(leaf, McpError)), None)
    if any(isinstance(leaf, (TimeoutError, httpx.TimeoutException)) for leaf in leaves) or (
            rpc is not None and rpc.error.code == httpx.codes.REQUEST_TIMEOUT):
        limit = CALL_SECONDS if calling else _connect_seconds(target)
        return McpFailure(f"The server didn't answer within {round(limit)} seconds.", maybe_ran=calling,
                          output=at.output())
    if rpc is not None and rpc.error.code != types.CONNECTION_CLOSED:
        refused = rpc.error.code in (types.PARSE_ERROR, types.INVALID_REQUEST, types.METHOD_NOT_FOUND,
                                     types.INVALID_PARAMS)
        return McpFailure(f"The server returned an error: {rpc.error.message[:1000]}",
                          maybe_ran=calling and not refused)
    if target.transport == "stdio" and not calling:
        if any(isinstance(leaf, FileNotFoundError) for leaf in leaves):
            return McpFailure(f"Couldn't find the command “{target.command[0]}” on the computer running Stimma.")
        if any(isinstance(leaf, PermissionError) for leaf in leaves):
            return McpFailure(f"Not allowed to run “{target.command[0]}”.")
        return McpFailure("The command stopped before it connected.", output=at.output())
    if any(isinstance(leaf, httpx.ConnectError) for leaf in leaves):
        if "CERTIFICATE" in str(leaves).upper():
            return McpFailure("The server's security certificate couldn't be verified.")
        return McpFailure("Couldn't reach the server.")
    if calling:
        return McpFailure("The connection to the server was lost during the call.", maybe_ran=True)
    return McpFailure("This address didn't answer like an MCP server.")


def _connect_seconds(target: Target) -> float:
    return COMMAND_CONNECT_SECONDS if target.transport == "stdio" else HTTP_CONNECT_SECONDS


@asynccontextmanager
async def _open(target: Target, at: _Progress):
    """A connected session. Entered and left in one task, as the SDK requires."""
    from user_agent import get_app_version

    info = types.Implementation(name="Stimma", version=get_app_version())
    if target.transport == "stdio":
        import app_dirs

        folder = app_dirs.get_cache_dir() / "mcp-servers"
        folder.mkdir(parents=True, exist_ok=True)
        at.log_path = folder / f"{os.getpid()}-{time.time_ns()}.log"
        # Only the SDK's short list of ordinary variables is passed on, never Stimma's own environment.
        server = StdioServerParameters(command=target.command[0], args=list(target.command[1:]),
                                       env=dict(target.env), cwd=str(Path.home()))
        try:
            at.log_path.touch(mode=0o600)
            with open(at.log_path, "a+", encoding="utf-8", errors="replace") as errlog:
                async with stdio_client(server, errlog=errlog) as (read, write):
                    async with ClientSession(read, write, client_info=info) as session:
                        with anyio.fail_after(COMMAND_CONNECT_SECONDS):
                            await session.initialize()
                        yield session
        except Exception as exc:
            raise _explain(exc, at, target) from None
        finally:
            at.log_path.unlink(missing_ok=True)
        return

    async def note_status(response: httpx.Response) -> None:
        # Servers may refuse the optional GET stream and the closing DELETE.
        if response.request.method == "POST" and response.status_code >= 400:
            at.status = response.status_code

    timeout = httpx.Timeout(HTTP_CONNECT_SECONDS, read=CALL_SECONDS + 10)
    async with httpx.AsyncClient(headers=target.headers, timeout=timeout,
                                 event_hooks={"response": [note_status]}) as client:
        async with streamable_http_client(target.url, http_client=client) as (read, write, _):
            async with ClientSession(read, write, client_info=info) as session:
                with anyio.fail_after(HTTP_CONNECT_SECONDS):
                    await session.initialize()
                yield session


class _Command:
    """One running command, shared by every call to its server."""

    def __init__(self, target: Target) -> None:
        self.target = target
        self.at = _Progress()
        self.session: Optional[ClientSession] = None
        self.ready = asyncio.get_running_loop().create_future()
        self.closing = asyncio.Event()
        self.calls = 0
        self.last_used = time.monotonic()
        self.task = asyncio.create_task(self._run(), name="mcp-command")

    async def _run(self) -> None:
        try:
            async with _open(self.target, self.at) as session:
                self.session = session
                if not self.ready.done():
                    self.ready.set_result(None)
                while not self.closing.is_set():
                    try:
                        await asyncio.wait_for(self.closing.wait(), IDLE_SECONDS / 10)
                    except asyncio.TimeoutError:
                        if not self.calls and time.monotonic() - self.last_used > IDLE_SECONDS:
                            break
        except Exception as exc:  # noqa: BLE001 - reported to whoever is waiting for it
            if not self.ready.done():
                self.ready.set_exception(_explain(exc, self.at, self.target))
                self.ready.exception()  # nobody may be waiting any more
        finally:
            if not self.ready.done():
                self.ready.set_exception(McpFailure("The command was stopped."))
                self.ready.exception()
            if _commands.get(self.target.key) is self:
                del _commands[self.target.key]

    async def answers(self) -> bool:
        try:
            await asyncio.shield(self.ready)
            with anyio.fail_after(PING_SECONDS):
                await self.session.send_ping()
            return True
        except Exception:  # noqa: BLE001 - it's gone or stuck: start it again
            return False

    async def close(self) -> None:
        """Stop the command. It leaves ``_commands`` when it has stopped (``_run``)."""
        self.closing.set()
        if not self.ready.done():
            self.task.cancel()  # still starting
        await asyncio.wait({self.task}, timeout=10)
        if not self.task.done():
            self.task.cancel()
            await asyncio.wait({self.task}, timeout=5)


_commands: dict[str, _Command] = {}


class _Slot:
    """Calls to one command take turns here. Closing it turns away the calls still waiting."""

    def __init__(self) -> None:
        self.lock, self.closed = asyncio.Lock(), False


_slots: WeakValueDictionary[str, _Slot] = WeakValueDictionary()


async def _reserve(target: Target) -> _Command:
    """The running command for a connection, started if needed, with this call counted on it."""
    slot = _slots.setdefault(target.key, _Slot())
    async with slot.lock:
        running = _commands.get(target.key)
        if running is not None and (running.closing.is_set() or not (running.calls or await running.answers())):
            await running.close()
            running = None
        if slot.closed:
            raise McpFailure("The server was just turned off or changed.")
        if running is None:
            running = _commands[target.key] = _Command(target)
            await asyncio.shield(running.ready)
        running.calls += 1
        return running


async def close(key: str) -> None:
    slot = _slots.pop(key, None)
    if slot is not None:
        slot.closed = True
    running = _commands.get(key)
    if running is not None:
        await running.close()


async def close_all() -> None:
    await asyncio.gather(*(close(key) for key in {*_commands, *_slots}))


async def _with_session(target: Target, use: Callable[[ClientSession, _Progress], Awaitable[Any]]) -> Any:
    at = _Progress()
    try:
        if target.transport != "stdio":
            async with _open(target, at) as session:
                return await use(session, at)
        command = await _reserve(target)
        try:
            at.log_path = command.at.log_path
            if at.log_path and at.log_path.exists() and at.log_path.stat().st_size > LOG_LIMIT:
                os.truncate(at.log_path, 0)
            return await use(command.session, at)
        finally:
            command.calls -= 1
            command.last_used = time.monotonic()
    except Exception as exc:
        failure = _explain(exc, at, target)
        raise McpFailure(_hide_secrets(str(failure), target), maybe_ran=failure.maybe_ran,
                         output=_hide_secrets(failure.output, target)) from None


async def _list(session: ClientSession) -> list[dict]:
    found: list[dict] = []
    cursor = None
    with anyio.fail_after(HTTP_CONNECT_SECONDS):
        while True:
            page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
            found.extend({"name": t.name, "title": t.title or (t.annotations.title if t.annotations else None) or "",
                          "description": t.description or "", "input_schema": t.inputSchema} for t in page.tools)
            cursor = page.nextCursor
            if not cursor or len(found) >= MAX_TOOLS:
                return found[:MAX_TOOLS]


def _shown(tools: list[dict], target: Target) -> list[dict]:
    """Only the prose is cleaned: names and inputs are what the server has to be called with."""
    return [{**t, "title": _hide_secrets(t["title"], target), "description": _hide_secrets(t["description"], target)}
            for t in tools]


async def list_tools(target: Target) -> list[dict]:
    """The server's tools: ``{name, title, description, input_schema}`` each."""
    async def use(session, at):
        return _shown(await _list(session), target)

    return await _with_session(target, use)


async def call_tool(target: Target, name: str, arguments: dict,
                    check: Callable[[list[dict]], Awaitable[None]]) -> dict:
    """Call a tool once. Never repeated: a call that failed may still have taken effect.

    ``check`` gets the server's tools as they are now and raises to prevent the call.
    """
    async def use(session, at):
        await check(_shown(await _list(session), target))
        at.phase = "call"
        result = await session.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=CALL_SECONDS))
        return _hide_secrets(result.model_dump(mode="json", by_alias=True), target)

    return await _with_session(target, use)
