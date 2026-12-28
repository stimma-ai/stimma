"""Real MCP servers for tests: one reached by URL, one run as a command."""
import contextlib
import socket
import sys
import threading
import time
from dataclasses import dataclass, field

import uvicorn
from mcp import McpError, types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

SEND = {"name": "send", "description": "Send a push notification.",
        "inputSchema": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string"}, "priority": {"type": "string", "enum": ["low", "high"]}}}}
SLOW = {"name": "slow", "description": "Takes a while.", "inputSchema": {"type": "object", "properties": {}}}

# A command that keeps a count, so a test can tell whether the same process answered.
COUNTER = '''
import os
from mcp.server.fastmcp import FastMCP
server, seen = FastMCP("counter"), []
@server.tool()
def count() -> str:
    """Count calls."""
    seen.append(1)
    return f"{len(seen)} mode={os.environ.get('COUNTER_MODE')} leaked={os.environ.get('STIMMA_TEST_SECRET')}"
@server.tool()
def die() -> str:
    """Stop the server."""
    os._exit(1)
server.run()
'''


def counter_command(folder) -> list[str]:
    path = folder / "counter.py"
    path.write_text(COUNTER)
    return [sys.executable, str(path)]


@dataclass
class HttpServer:
    port: int
    token: str = "s3cret-token"
    tools: list = field(default_factory=lambda: [dict(SEND), dict(SLOW)])
    calls: list = field(default_factory=list)
    reply: list = field(default_factory=lambda: [types.TextContent(type="text", text="delivered")])
    rpc_error: int = 0  # answer calls with this JSON-RPC error
    status: int = 0  # answer everything with this HTTP status instead

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"


@contextlib.contextmanager
def http_server():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        state = HttpServer(probe.getsockname()[1])
    server = Server("push")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(**t) for t in state.tools]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        import anyio
        state.calls.append((name, arguments))
        if name == "slow":
            await anyio.sleep(5)
        return state.reply

    run_tool = server.request_handlers[types.CallToolRequest]

    async def call_or_fail(request):
        if state.rpc_error:
            raise McpError(types.ErrorData(code=state.rpc_error, message="no"))
        return await run_tool(request)

    server.request_handlers[types.CallToolRequest] = call_or_fail

    manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            async with manager.run():
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        sent = dict(scope["headers"]).get(b"authorization", b"").decode()
        # Any path answers, like a host with several endpoints.
        status = state.status or (0 if sent == (f"Bearer {state.token}" if state.token else "") else 401)
        if status:
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await manager.handle_request(scope, receive, send)

    running = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=state.port, log_level="error"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        time.sleep(0.02)
    try:
        yield state
    finally:
        running.should_exit = True
        thread.join(10)
