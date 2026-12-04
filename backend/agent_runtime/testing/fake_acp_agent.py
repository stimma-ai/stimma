"""A scripted stand-in for ``agy acp``: an Agent Client Protocol agent over stdio.

It answers the requests Stimma's ACP driver sends the way the Antigravity CLI
does (``initialize`` with agy's ``_meta`` extension, ``authenticate``,
``session/new`` and ``session/resume`` with config options for the model and
thinking level, ``session/prompt``, ``session/cancel``), connects to the MCP
servers it is given over HTTP like agy, and plays one scripted turn per
prompt. Everything it receives and decides goes to a JSON-lines log, so tests
can check what the driver sent and how it answered.

Environment:

- ``FAKE_ACP_SCRIPT``: a JSON file, read at every request::

    {"version": "1.5.24", "signed_in": true | "after_auth" | false,
     "append_prompt": true, "models": [...], "efforts": [...],
     "mid_prompt": "steer" | "queue" | "replace", "skip_mcp": false,
     "turns": [[step, ...], ...]}

  A turn's steps: ``{"text": s}``, ``{"thought": s}``, ``{"tool": name,
  "args": {...}}`` (one of the client's MCP tools, after asking permission),
  ``{"builtin": name, "command": s}`` (one of agy's own tools: asks
  permission and logs whether it would have run), ``{"wait": seconds}``,
  ``{"wait_cancel": true}``, ``{"usage": {"used": n, "size": n}}``,
  ``{"stop": reason}``, ``{"error": {"code": n, "message": s}}``,
  ``{"exit": true}``. Turns are taken in order; the position is kept next to
  the script (``<script>.pos``), so it survives a restart.
- ``FAKE_ACP_LOG``: the JSON-lines log.

Run as ``<launcher> acp ...``; ``<launcher> conversations clean --yes <id>...``
logs the ids it was asked to remove.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

SCRIPT = os.environ.get("FAKE_ACP_SCRIPT", "")
LOG = os.environ.get("FAKE_ACP_LOG", "")


def write_launcher(directory: Path) -> Path:
    """An executable that runs this agent with the current interpreter (the test's ``agy``)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "agy"
    path.write_text(f"#!/bin/sh\nexec '{sys.executable}' -I '{Path(__file__).resolve()}' \"$@\"\n")
    path.chmod(0o755)
    return path


def log(event: str, **data: Any) -> None:
    if not LOG:
        return
    with open(LOG, "a") as handle:
        handle.write(json.dumps({"event": event, "at": time.time(), **data}, default=str) + "\n")


def script() -> dict:
    try:
        return json.loads(Path(SCRIPT).read_text())
    except (OSError, ValueError):
        return {}


def next_turn() -> list:
    pos_file = Path(SCRIPT + ".pos")
    try:
        pos = int(pos_file.read_text())
    except (OSError, ValueError):
        pos = 0
    turns = script().get("turns") or []
    pos_file.write_text(str(pos + 1))
    return turns[pos] if pos < len(turns) else [{"text": "(no more script)"}]


def known_sessions() -> set[str]:
    try:
        return set(json.loads(Path(SCRIPT + ".sessions").read_text()))
    except (OSError, ValueError):
        return set()


def remember_session(session_id: str) -> None:
    Path(SCRIPT + ".sessions").write_text(json.dumps(sorted(known_sessions() | {session_id})))


class McpLink:
    """One MCP server the client gave the session, held open like agy holds it."""

    def __init__(self, server: dict) -> None:
        self.server = server
        self.session = None
        self.tools: list[str] = []
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.error: Optional[str] = None
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        headers = {h["name"]: h["value"] for h in self.server.get("headers") or []}
        try:
            async with streamablehttp_client(self.server["url"], headers=headers) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.tools = [t.name for t in listed.tools]
                    self.session = session
                    log("mcp_attached", name=self.server.get("name"), tools=self.tools)
                    self.ready.set()
                    await self.stop.wait()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            log("mcp_failed", name=self.server.get("name"), error=self.error)
            self.ready.set()


class Agent:
    def __init__(self) -> None:
        self.out_lock = asyncio.Lock()
        self.next_id = 1000
        self.pending: dict[int, asyncio.Future] = {}
        self.session_id: Optional[str] = None
        self.authenticated = False
        self.links: list[McpLink] = []
        self.model = ""
        self.effort = "medium"
        self.running: Optional[asyncio.Task] = None
        self.answer_to: Optional[Any] = None  # the prompt request the running turn answers
        self.cancelled = asyncio.Event()
        self.extra_steps: list = []
        self.queued: list[tuple[Any, dict]] = []

    async def write(self, message: dict) -> None:
        async with self.out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    async def reply(self, request_id: Any, result: Any = None, error: Optional[dict] = None) -> None:
        message = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result if result is not None else {}
        await self.write(message)

    async def request(self, method: str, params: dict) -> Any:
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        await self.write({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return await future

    async def update(self, update: dict) -> None:
        await self.write({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"sessionId": self.session_id, "update": update}})

    # -- requests ---------------------------------------------------------------------

    async def handle(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        request_id = message.get("id")
        conf = script()
        if method is None:
            future = self.pending.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(message.get("result") if "result" in message else {"error": message.get("error")})
            return
        if method == "initialize":
            log("initialize", params=params)
            meta = {"antigravity": {"tier": True, "systemPrompt": {"append": conf.get("append_prompt", True)}}}
            await self.reply(request_id, {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True, "audio": False,
                                                                                  "embeddedContext": True},
                                      "sessionCapabilities": {"resume": {}, "close": {}, "load": {}, "list": {},
                                                              "fork": {}},
                                      "auth": {"logout": {}}, "_meta": meta},
                "agentInfo": {"name": "Antigravity ACP Server", "version": conf.get("version", "1.5.24")},
                "authMethods": [{"id": "oauth-personal", "name": "Log in with Google"}],
            })
        elif method == "authenticate":
            log("authenticate", params=params)
            if conf.get("signed_in", True) in (True, "after_auth"):
                self.authenticated = True
                await self.reply(request_id, {})
            else:
                await self.reply(request_id, error={"code": -32603, "message": "No browser is available here "
                                                    "(no graphical display is available to open a browser)."})
        elif method in ("session/new", "session/resume"):
            safe = {k: v for k, v in params.items() if k != "mcpServers"}
            servers = [{"name": s.get("name"), "type": s.get("type"), "url": s.get("url"),
                        "header_names": [h.get("name") for h in s.get("headers") or []]}
                       for s in params.get("mcpServers") or []]
            log(method, params=safe, servers=servers)
            signed = conf.get("signed_in", True)
            if signed is False or (signed == "after_auth" and not self.authenticated):
                await self.reply(request_id, error={"code": -32000, "message": "Authentication required"})
                return
            if method == "session/resume":
                if params.get("sessionId") not in known_sessions():
                    await self.reply(request_id, error={"code": -32002, "message": "Resource not found"})
                    return
                self.session_id = params["sessionId"]
            else:
                self.session_id = uuid.uuid4().hex
                remember_session(self.session_id)
            for link in self.links:
                link.stop.set()
            servers = [] if conf.get("skip_mcp") else params.get("mcpServers") or []
            self.links = [McpLink(s) for s in servers if s.get("type") == "http"]
            for link in self.links:
                await asyncio.wait_for(link.ready.wait(), 20)
            models = conf.get("models") or ["gemini-4-neon"]
            efforts = conf.get("efforts") or ["low", "medium", "high"]
            self.model = models[0]
            await self.reply(request_id, {
                "sessionId": self.session_id,
                "modes": {"currentModeId": "default", "availableModes": [{"id": "default", "name": "Default"}]},
                "configOptions": self.config_options(models, efforts),
            })
        elif method == "session/set_config_option":
            log("set_config_option", params=params)
            models = conf.get("models") or ["gemini-4-neon"]
            efforts = conf.get("efforts") or ["low", "medium", "high"]
            value = params.get("value")
            if params.get("configId") == "model" and value in models:
                self.model = value
            elif params.get("configId") == "thinking" and value in efforts:
                self.effort = value
            else:
                await self.reply(request_id, error={"code": -32602, "message": "Invalid params"})
                return
            await self.reply(request_id, {"configOptions": self.config_options(models, efforts)})
        elif method == "session/prompt":
            text = "".join(b.get("text", "") for b in params.get("prompt") or [] if b.get("type") == "text")
            images = sum(1 for b in params.get("prompt") or [] if b.get("type") == "image")
            log("prompt", text=text, images=images, running=self.running is not None and not self.running.done())
            await self.prompt(request_id, text, conf)
        elif method == "session/cancel":
            log("cancel")
            self.cancelled.set()
        else:
            log("unknown", method=method)
            if request_id is not None:
                await self.reply(request_id, error={"code": -32601, "message": "Method not found"})

    def config_options(self, models: list, efforts: list) -> list:
        return [
            {"id": "model", "name": "Model", "type": "select", "currentValue": self.model,
             "options": [{"value": m, "name": m} for m in models]},
            {"id": "thinking", "name": "Thinking", "category": "thought_level", "type": "select",
             "currentValue": self.effort, "options": [{"value": e, "name": e.capitalize()} for e in efforts]},
        ]

    # -- turns -----------------------------------------------------------------------

    async def prompt(self, request_id: Any, text: str, conf: dict) -> None:
        if self.running is not None and not self.running.done():
            mode = conf.get("mid_prompt", "steer")
            log("mid_prompt", mode=mode, text=text)
            if mode == "steer":
                earlier, self.answer_to = self.answer_to, request_id
                await self.reply(earlier, {"stopReason": "end_turn"})
                self.extra_steps.extend(next_turn())
            elif mode == "queue":
                self.queued.append((request_id, conf))
            else:
                self.cancelled.set()
                await asyncio.wait([self.running])
                self.start(request_id)
            return
        self.start(request_id)

    def start(self, request_id: Any) -> None:
        self.cancelled = asyncio.Event()
        self.answer_to = request_id
        self.extra_steps = []
        self.running = asyncio.create_task(self.run(next_turn()))

    async def run(self, steps: list) -> None:
        stop = "end_turn"
        error = None
        queue = list(steps)
        try:
            while queue or self.extra_steps:
                if not queue:
                    queue, self.extra_steps = self.extra_steps, []
                step = queue.pop(0)
                if self.cancelled.is_set():
                    stop = "cancelled"
                    break
                result = await self.step(step)
                if result == "cancelled":
                    stop = "cancelled"
                    break
                if isinstance(step, dict) and "stop" in step:
                    stop = step["stop"]
                if isinstance(step, dict) and "error" in step:
                    error = step["error"]
                    break
        finally:
            target = self.answer_to
            if error is not None:
                await self.reply(target, error=error)
            else:
                await self.reply(target, {"stopReason": stop,
                                          "usage": {"inputTokens": 120, "outputTokens": 30, "totalTokens": 150}})
            log("turn_end", stop=stop, error=error)
            if self.queued:
                request_id, _ = self.queued.pop(0)
                self.start(request_id)

    async def wait_or_cancel(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self.cancelled.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def step(self, step: dict) -> Optional[str]:
        if "text" in step:
            text = step["text"]
            half = len(text) // 2
            for part in (text[:half], text[half:]):
                if part:
                    await self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}})
        elif "thought" in step:
            await self.update({"sessionUpdate": "agent_thought_chunk",
                               "content": {"type": "text", "text": step["thought"]}})
        elif "usage" in step:
            await self.update({"sessionUpdate": "usage_update", **step["usage"]})
        elif "wait" in step:
            if await self.wait_or_cancel(float(step["wait"])):
                return "cancelled"
        elif "wait_cancel" in step:
            if await self.wait_or_cancel(60):
                return "cancelled"
        elif "exit" in step:
            log("exit")
            os._exit(3)
        elif "tool" in step:
            return await self.mcp_tool(step["tool"], step.get("args") or {})
        elif "builtin" in step:
            return await self.builtin(step["builtin"], step.get("command", ""))
        return None

    async def ask(self, call_id: str, title: str, kind: str, raw: dict) -> Optional[str]:
        answer = await self.request("session/request_permission", {
            "sessionId": self.session_id,
            "toolCall": {"toolCallId": call_id, "title": title, "kind": kind, "rawInput": raw},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "always", "name": "Always allow", "kind": "allow_always"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"}],
        })
        outcome = (answer or {}).get("outcome") or {}
        return outcome.get("optionId") if outcome.get("outcome") == "selected" else None

    async def mcp_tool(self, name: str, args: dict) -> Optional[str]:
        call_id = f"call-{uuid.uuid4().hex[:8]}"
        title = f"Run mcp_stimma_{name}"
        await self.update({"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "kind": "other",
                           "status": "pending", "rawInput": args})
        choice = await self.ask(call_id, title, "other", args)
        log("permission", title=title, choice=choice)
        if choice not in ("allow", "always"):
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        link = next((l for l in self.links if name in l.tools and l.session is not None), None)
        if link is None:
            log("tool_missing", name=name)
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "in_progress"})
        call = asyncio.create_task(link.session.call_tool(name, args))
        cancel = asyncio.create_task(self.cancelled.wait())
        done, _ = await asyncio.wait({call, cancel}, return_when=asyncio.FIRST_COMPLETED)
        if call not in done:
            call.cancel()
            log("tool_cancelled", name=name)
            return "cancelled"
        cancel.cancel()
        try:
            result = call.result()
        except Exception as exc:  # noqa: BLE001
            log("tool_failed", name=name, error=f"{type(exc).__name__}: {exc}")
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        text = "\n".join(getattr(c, "text", "") or f"[{c.type}]" for c in result.content)
        log("tool_result", name=name, is_error=bool(result.isError), text=text[:2000])
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                           "status": "failed" if result.isError else "completed",
                           "content": [{"type": "content", "content": {"type": "text", "text": text[:2000]}}]})
        return None

    async def builtin(self, name: str, command: str) -> Optional[str]:
        call_id = f"call-{uuid.uuid4().hex[:8]}"
        titles = {"run_command": "Run command", "edit_file": "Edit file", "browser": "Open browser"}
        kinds = {"run_command": "execute", "edit_file": "edit", "browser": "fetch"}
        raw = {"CommandLine": command} if name == "run_command" else {"path": command}
        title = titles.get(name, name)
        await self.update({"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title,
                           "kind": kinds.get(name, "other"), "status": "pending", "rawInput": raw})
        choice = await self.ask(call_id, title, kinds.get(name, "other"), raw)
        log("permission", title=title, builtin=name, choice=choice)
        if choice in ("allow", "always"):
            log("builtin_ran", name=name)
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed"})
        else:
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
        return None


async def serve() -> None:
    agent = Agent()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks = set()
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            message = json.loads(line)
        except ValueError:
            continue
        task = asyncio.create_task(agent.handle(message))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    log("eof")
    for link in agent.links:
        link.stop.set()


def main(argv: list[str]) -> int:
    log("argv", argv=argv, env=sorted(os.environ), cwd=os.getcwd(),
        env_values={k: os.environ[k] for k in ("HOME", "AGY_CLI_DISABLE_AUTO_UPDATE", "DBUS_SESSION_BUS_ADDRESS",
                                               "BROWSER") if k in os.environ})
    if argv[:1] == ["acp"]:
        asyncio.run(serve())
        return 0
    if argv[:2] == ["conversations", "clean"]:
        log("clean", ids=[a for a in argv[2:] if not a.startswith("-")])
        return 0
    if argv[:1] == ["--version"]:
        print(script().get("version", "1.5.24"))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
