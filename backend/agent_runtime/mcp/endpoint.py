"""Stimma's stateful MCP server, mounted at ``/agent-mcp/``.

Streamable HTTP with sessions (progress notifications and cancel need them),
on the backend's own event loop. Every request carries a bearer token; the
token's grant (``grants``) decides the tools listed, the access check and
the call path. The grant is the session's owner: the MCP session manager
answers 404 to a request on a session another grant opened, and revoking a
grant closes the sessions it opened.

Like the outside-assistant server (``mcp_server.server.Gateway``), an
``Origin`` other than our own is refused and each call runs inside its
profile's scope.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from typing import Any, Optional

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent
from starlette.requests import Request
from starlette.responses import JSONResponse

from core.logging import get_logger
from mcp_server.logging import protect_sdk_logs

from . import tools as mcp_tools
from .grants import ChatGrant, Grant, grants

log = get_logger(__name__)
protect_sdk_logs()

PATH = "/agent-mcp"
TOOL_USE_ID_META = "claudecode/toolUseId"


def _grant_from_context(server: Server) -> Optional[Grant]:
    request = server.request_context.request
    return request.scope.get("stimma_grant") if request is not None else None


def _meta_value(meta: Any, key: str) -> Optional[str]:
    if meta is None:
        return None
    extra = getattr(meta, "model_extra", None) or {}
    value = extra.get(key)
    return str(value) if value is not None else None


def _content(receipt) -> list:
    blocks = []
    for block in receipt.content:
        if block.get("type") == "image":
            blocks.append(ImageContent(type="image", mimeType=block.get("mimeType", "image/jpeg"), data=block["data"]))
        else:
            blocks.append(TextContent(type="text", text=str(block.get("text", ""))))
    return blocks


def build_server() -> Server:
    server = Server("Stimma")

    @server.list_tools()
    async def list_tools():
        grant = _grant_from_context(server)
        return mcp_tools.for_grant(grant) if grant is not None else []

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict):
        from agent_runtime import dispatch

        grant = _grant_from_context(server)
        if not isinstance(grant, ChatGrant):
            return CallToolResult(isError=True, content=[TextContent(type="text", text="Unknown tool.")])
        context = server.request_context
        # Without the harness's own call id, the MCP session and request id name the call: request
        # ids start over in every session, and a receipt must never answer another session's call.
        mcp_session = context.request.headers.get("mcp-session-id", "") if context.request is not None else ""
        tool_use_id = (_meta_value(context.meta, TOOL_USE_ID_META)
                       or f"{dispatch.UNNAMED_CALL_PREFIX}{mcp_session[:32]}-{context.request_id}")
        progress_token = getattr(context.meta, "progressToken", None) if context.meta else None

        async def progress(elapsed: float, message: Optional[str]) -> None:
            if progress_token is not None:
                await context.session.send_progress_notification(
                    progress_token, elapsed, None, message=message, related_request_id=context.request_id)

        # The receipt is committed before this returns. It counts as delivered
        # only once the harness commits it (the actor hears that), not here:
        # this response can be lost, and a retry gets the same receipt.
        # Stimma's own model work inside the call (a delegated task) runs on the chat's model.
        receipt = await dispatch.call(grant, tool_use_id, name, arguments or {}, progress=progress,
                                      model_slug=grant.model_slug)
        return CallToolResult(isError=receipt.is_error, content=_content(receipt))

    return server


class AgentMcpEndpoint:
    """The ASGI app: Origin and bearer checks, then the SDK's session manager."""

    def __init__(self) -> None:
        self.server = build_server()
        self.manager: Optional[StreamableHTTPSessionManager] = None
        # MCP session id -> grant id, and the reverse, so revoking a grant closes its sessions.
        self._sessions: dict[str, str] = {}
        self.events: list[tuple[str, str, Optional[str]]] = []  # (grant id, method, session id); for checks
        grants.on_revoke(self._close_grant_sessions)

    def _new_manager(self) -> StreamableHTTPSessionManager:
        return StreamableHTTPSessionManager(
            self.server, json_response=False, stateless=False,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @asynccontextmanager
    async def lifespan(self):
        # sse-starlette keeps one exit event per process, bound to the loop that
        # first used it; this server always runs on the backend's loop.
        self.manager = self._new_manager()
        async with self.manager.run():
            try:
                yield
            finally:
                self._sessions.clear()
        self.manager = None

    async def wait_until_serving(self, timeout: float = 300.0) -> bool:
        """True once this endpoint runs and the backend's listener accepts connections on its port.

        A harness started before both are up can't reach Stimma's tools.
        False if that doesn't happen within ``timeout`` seconds.
        """
        from core.listener import port

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self.manager is not None:
                try:
                    _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port()), 1.0)
                except (OSError, asyncio.TimeoutError):
                    pass
                else:
                    writer.close()
                    with suppress(Exception):
                        await writer.wait_closed()
                    return True
            await asyncio.sleep(0.1)
        return False

    def attached(self, grant_id: str) -> set[str]:
        """The MCP methods this grant's harness has sent (initialize, tools/list...)."""
        return {method for gid, method, _ in self.events if gid == grant_id}

    def _close_grant_sessions(self, grant_id: str) -> None:
        manager = self.manager
        if manager is None:
            return

        for session_id, owner in list(self._sessions.items()):
            if owner != grant_id:
                continue
            self._sessions.pop(session_id, None)
            transport = manager._server_instances.get(session_id)
            if transport is not None:
                try:
                    asyncio.get_running_loop().create_task(manager._discard_session(session_id, transport))
                except RuntimeError:
                    pass

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            await JSONResponse({"error": "forbidden_origin"}, status_code=403)(scope, receive, send)
            return
        bearer = request.headers.get("authorization", "")
        token = bearer[7:] if bearer.startswith("Bearer ") and len(bearer) <= 256 else None
        grant = grants.lookup(token) if token else None
        if grant is None or self.manager is None:
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        body = b""
        if scope.get("method") == "POST":
            more = True
            while more:
                message = await receive()
                body += message.get("body", b"")
                more = message.get("more_body", False)
        session_id = request.headers.get("mcp-session-id")
        for method in _methods(body):
            self.events.append((grant.grant_id, method, session_id))
        if len(self.events) > 2000:
            del self.events[:1000]
        scope["stimma_grant"] = grant
        # The session manager compares this principal with the one that opened the session.
        scope["user"] = AuthenticatedUser(AccessToken(token=grant.grant_id, client_id=grant.grant_id,
                                                      scopes=[grant.kind], subject=grant.profile_id))
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def capture(message):
            if message.get("type") == "http.response.start" and session_id is None:
                for key, value in message.get("headers") or []:
                    if key.decode().lower() == "mcp-session-id":
                        self._sessions[value.decode()] = grant.grant_id
            await send(message)

        await self.manager.handle_request(scope, replay, capture)


def _methods(body: bytes) -> list[str]:
    if not body:
        return []
    try:
        payload = json.loads(body)
    except ValueError:
        return []
    messages = payload if isinstance(payload, list) else [payload]
    return [m["method"] for m in messages if isinstance(m, dict) and isinstance(m.get("method"), str)]


endpoint = AgentMcpEndpoint()
