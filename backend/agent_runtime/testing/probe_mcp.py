"""A small MCP server for harness tests: stateful streamable HTTP behind a bearer token.

It stands in for Stimma's per-chat agent endpoint while drivers are tested
against real vendor binaries. It records every JSON-RPC message it receives
(with the token that sent it), so a test can check that a harness attached
the tools with a given token, that a cancel reached a running tool, and that
a revoked token stops working.

Tools:

- ``echo(text)`` returns the text.
- ``slow(label, seconds)`` runs until ``seconds`` pass or the test releases
  ``label``, sending a progress message each second when the caller asked for
  progress. It records ``started``, ``finished`` or ``cancelled``.
- ``slow_read`` is ``slow`` annotated read-only (``readOnlyHint``).
- ``image()`` returns a small PNG.
"""
from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Optional

import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, Tool, ToolAnnotations
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount

# 8x8 opaque PNG (a single flat color), small enough to inline.
PNG_8X8 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGM8oRHFgA0wYRUdtBIABsEBWvOjkdAAAAAASUVORK5CYII="
)


@dataclass
class McpEvent:
    kind: str  # a JSON-RPC method, or "started" / "finished" / "cancelled" / "rejected"
    token: Optional[str] = None
    session: Optional[str] = None
    detail: Any = None
    at: float = field(default_factory=time.monotonic)


class ProbeMcpServer:
    def __init__(self, tokens: tuple[str, ...] = ("token-a",)) -> None:
        self.tokens = set(tokens)
        self.events: list[McpEvent] = []
        self._releases: dict[str, threading.Event] = {}
        self._lock = threading.Condition()
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None

    # -- test controls --

    def issue(self, token: str) -> None:
        with self._lock:
            self.tokens.add(token)

    def revoke(self, token: str) -> None:
        with self._lock:
            self.tokens.discard(token)

    def release(self, label: str) -> None:
        self._release_event(label).set()

    def _release_event(self, label: str) -> threading.Event:
        with self._lock:
            return self._releases.setdefault(label, threading.Event())

    def record(self, event: McpEvent) -> None:
        with self._lock:
            self.events.append(event)
            self._lock.notify_all()

    def kinds(self, kind: str) -> list[McpEvent]:
        with self._lock:
            return [e for e in self.events if e.kind == kind]

    def wait_for(self, predicate, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._lock:
            while not predicate(self):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._lock.wait(min(remaining, 0.5))
            return True

    def config(self, token: str, name: str = "stimma") -> dict:
        """The ``mcp_servers`` entry for a Claude Agent SDK session."""
        return {name: {"type": "http", "url": self.url, "headers": {"Authorization": f"Bearer {token}"}}}

    @property
    def url(self) -> str:
        assert self._sock is not None, "server not started"
        return f"http://127.0.0.1:{self._sock.getsockname()[1]}/mcp/"

    # -- lifecycle --

    def start(self) -> "ProbeMcpServer":
        # sse-starlette keeps one exit event per process, bound to the loop
        # that first used it; each probe server runs its own loop.
        from sse_starlette.sse import AppStatus

        AppStatus.should_exit_event = None
        app = self._app()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on", loop="asyncio"))
        self._thread = threading.Thread(target=self._server.run, kwargs={"sockets": [self._sock]},
                                        name="probe-mcp", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("probe MCP server didn't start")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            if self._thread is not None:
                self._thread.join(timeout=10)
            self._server = None
        if self._sock is not None:
            self._sock.close()

    def __enter__(self) -> "ProbeMcpServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- the app --

    def _app(self):
        probe = self
        server = Server("stimma-probe")

        slow_schema = {"type": "object", "properties": {"label": {"type": "string"}, "seconds": {"type": "number"}},
                       "required": ["label", "seconds"]}

        @server.list_tools()
        async def list_tools():
            return [
                Tool(name="echo", description="Return the given text.",
                     inputSchema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}),
                Tool(name="slow", description="Wait, then return. Used to test long and parallel calls.",
                     inputSchema=slow_schema),
                Tool(name="slow_read", description="Like slow, but marked read-only.",
                     inputSchema=slow_schema, annotations=ToolAnnotations(readOnlyHint=True)),
                Tool(name="image", description="Return a small image.",
                     inputSchema={"type": "object", "properties": {}}),
            ]

        @server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict):
            context = server.request_context
            token = context.request.scope.get("probe_token") if context.request else None
            if name == "echo":
                return CallToolResult(content=[TextContent(type="text", text=str(arguments.get("text", "")))])
            if name == "image":
                return CallToolResult(content=[ImageContent(type="image", mimeType="image/png",
                                                            data=base64.b64encode(PNG_8X8).decode())])
            if name in ("slow", "slow_read"):
                label = str(arguments.get("label", ""))
                seconds = float(arguments.get("seconds", 1))
                release = probe._release_event(label)
                probe.record(McpEvent("started", token, detail=label))
                progress_token = context.meta.progressToken if context.meta else None
                began = time.monotonic()
                try:
                    tick = 0
                    while time.monotonic() - began < seconds and not release.is_set():
                        await asyncio.sleep(0.1)
                        tick += 1
                        if progress_token is not None and tick % 10 == 0:
                            await context.session.send_progress_notification(
                                progress_token, time.monotonic() - began, seconds, message=f"{label} working",
                                related_request_id=context.request_id)
                except BaseException:
                    probe.record(McpEvent("cancelled", token, detail=label))
                    raise
                probe.record(McpEvent("finished", token, detail=label))
                return CallToolResult(content=[TextContent(type="text", text=f"{label} done")])
            return CallToolResult(isError=True, content=[TextContent(type="text", text=f"unknown tool {name}")])

        manager = StreamableHTTPSessionManager(
            server, json_response=False, stateless=False,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False))

        async def endpoint(scope, receive, send):
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            bearer = headers.get("authorization", "")
            token = bearer[7:] if bearer.startswith("Bearer ") else None
            session = headers.get("mcp-session-id")
            body = b""
            if scope.get("method") == "POST":
                more = True
                while more:
                    message = await receive()
                    body += message.get("body", b"")
                    more = message.get("more_body", False)
            with probe._lock:
                allowed = token in probe.tokens
            methods = _methods(body)
            if not allowed:
                for method in methods or [scope.get("method", "")]:
                    probe.record(McpEvent("rejected", token, session, detail=method))
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
            for method, params in methods:
                probe.record(McpEvent(method, token, session, detail=params))
            scope["probe_token"] = token
            sent = False

            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await manager.handle_request(scope, replay, send)

        @asynccontextmanager
        async def lifespan(app):
            async with manager.run():
                yield

        return Starlette(routes=[Mount("/mcp", app=endpoint)], lifespan=lifespan)


def _methods(body: bytes) -> list[tuple[str, Any]]:
    if not body:
        return []
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return []
    messages = payload if isinstance(payload, list) else [payload]
    return [(m.get("method"), m.get("params")) for m in messages if isinstance(m, dict) and m.get("method")]
