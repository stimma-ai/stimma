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

    {"version": "1.5.24", "signed_in": true | "after_auth" | false, "keyring": true,
     "append_prompt": true, "models": [...], "efforts": [...],
     "mid_prompt": "steer" | "queue" | "replace" | "reject" | [one per mid-turn prompt],
     "skip_mcp": false, "mode": "default", "modes": [...], "refuse_set_mode": false,
     "pre_allowed": [builtin, ...], "honor_disable": true, "clean_exit": null, "refusal_ends_turn": true,
     "turns": [[step, ...], ...]}

  A turn's steps: ``{"text": s}``, ``{"thought": s}``, ``{"tool": name,
  "args": {...}}`` (one of the client's MCP tools, after asking permission),
  ``{"builtin": name, "command": s, "seconds": n, "siblings": n}`` (one of agy's own tools:
  asks permission and logs whether it ran; a name in ``pre_allowed`` runs
  without asking, as agy does when its saved "Tool Permission" is
  ``always-proceed``, reporting progress once when it takes ``seconds``; every
  one runs that way when the settings.json this run reads (``<gemini dir>/<app
  data dir>/settings.json``) has ``toolPermission: always-proceed``; none
  is offered when the session asked for ``disableBuiltInTools`` and
  ``honor_disable`` is on, which agy 1.5.24 isn't), ``{"wait": seconds}``, ``{"wait_cancel": true}``,
  ``{"chunk": text}`` (one message chunk, unsplit),
  ``{"usage": {"used": n, "size": n}}``, ``{"mode": id}`` (agy switches the
  session's mode itself), ``{"stop": reason}``, ``{"meta": {...}}`` (the
  prompt answer's ``_meta``), ``{"error": {"code": n, "message": s}}``,
  ``{"exit": true}``. A refused built-in ends the turn there (``end_turn``), as agy 1.5.24 does,
  unless ``refusal_ends_turn`` is false; the next prompt plays the next turn. ``siblings``: the
  model's other calls in that reply, which agy then reports as new ``tool_call``\ s that failed. Tool calls are reported the way agy 1.5.24 reports them:
  ``in_progress`` first, then ``pending`` while it asks, then ``in_progress``
  and ``completed`` (allowed) or ``in_progress`` and ``failed`` (refused). Turns are taken in order; the position is kept next to
  the script (``<script>.pos``), so it survives a restart.
  With ``"model": {"base_url": url, "api_key": s}`` in the script, turns aren't
  scripted here: each prompt runs a small agent loop against an OpenAI Chat
  Completions server at ``url`` (the scripted fake model), offering it the
  session's MCP tools, running the calls it makes through MCP and sending the
  results back, until it answers without a call. The conversation is kept in
  the session's conversation file, so ``session/resume`` after a restart goes
  on where it was. A message sent mid-turn in ``steer`` mode joins the
  conversation before the next model request. A model error is reported the
  way agy reports one: a 429 as a ``refusal`` stop with agy's
  ``RESOURCE_EXHAUSTED`` notice, anything else as the turn's error.
- ``FAKE_ACP_LOG``: the JSON-lines log.
- ``FAKE_ACP_NO_KEYRING=1`` (or ``"keyring": false`` in the script): there is
  no system keyring, so agy keeps the sign-in as a file in the app data folder
  it runs with (``<gemini dir>/<app data dir>/fake-sign-in``): a fresh folder
  is signed out, whatever ``signed_in`` says. With a keyring (the default) the
  sign-in is the same in every folder.

Run as ``<launcher> acp [--gemini-dir D] [--app-data-dir A] ...`` (a ``--settings <file>``
before ``acp`` is logged; agy 1.5.24 doesn't apply it to ``agy acp``).
Each session keeps a conversation file where agy keeps its conversations
(``<gemini dir>/<app data dir>/conversations/<id>.pb``, by default under
``$HOME/.gemini/antigravity-cli``). ``<launcher> conversations clean --yes <id>...``
removes them from ``$HOME``'s store like agy; ``<launcher> usage --json`` answers SUCCESS while
``signed_in`` is true and records the sign-in (``account`` in the script) in agy's log (exit 1 with "not found" for an
unknown id; ``clean_exit`` forces another exit code).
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
FLAGS: dict[str, str] = {}  # agy's own command-line flags this run was given


def write_launcher(directory: Path, *, script: Optional[Path] = None, log_file: Optional[Path] = None) -> Path:
    """An executable that runs this agent with the current interpreter (the test's ``agy``).

    ``script`` and ``log_file`` are the defaults for ``FAKE_ACP_SCRIPT`` and ``FAKE_ACP_LOG`` when the
    environment doesn't name them (the connection's own commands, such as ``agy usage``, run without the
    variables a chat's connection declares).
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "agy"
    defaults = ""
    if script is not None:
        defaults += f"export FAKE_ACP_SCRIPT=\"${{FAKE_ACP_SCRIPT:-{script}}}\"\n"
    if log_file is not None:
        defaults += f"export FAKE_ACP_LOG=\"${{FAKE_ACP_LOG:-{log_file}}}\"\n"
    path.write_text(f"#!/bin/sh\n{defaults}exec '{sys.executable}' -I '{Path(__file__).resolve()}' \"$@\"\n")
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
    import fcntl

    pos_file = Path(SCRIPT + ".pos")
    # Several fake agents can start at once: take the turn under a lock so no two play the same one.
    with open(SCRIPT + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            pos = int(pos_file.read_text())
        except (OSError, ValueError):
            pos = 0
        pos_file.write_text(str(pos + 1))
    turns = script().get("turns") or []
    return turns[pos] if pos < len(turns) else [{"text": "(no more script)"}]


def known_sessions() -> set[str]:
    try:
        return set(json.loads(Path(SCRIPT + ".sessions").read_text()))
    except (OSError, ValueError):
        return set()


def remember_session(session_id: str) -> None:
    import fcntl

    with open(SCRIPT + ".sessions.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Replace the file whole: known_sessions() reads without the lock, and an
        # in-place rewrite lets a parallel reader see it empty and forget every session.
        tmp = Path(f"{SCRIPT}.sessions.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(sorted(known_sessions() | {session_id})))
        os.replace(tmp, SCRIPT + ".sessions")


def store_dir() -> Path:
    """Where this run keeps conversations: ``<gemini dir>/<app data dir>/conversations``."""
    return app_folder() / "conversations"


def app_folder() -> Path:
    """The app data folder this run reads its settings (and, without a keyring, its sign-in) from."""
    gemini = Path(FLAGS.get("--gemini-dir") or Path(os.environ.get("HOME", "/nonexistent")) / ".gemini")
    return gemini / FLAGS.get("--app-data-dir", "antigravity-cli")


def tool_permission() -> Optional[str]:
    try:
        value = json.loads((app_folder() / "settings.json").read_text()).get("toolPermission")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def has_keyring() -> bool:
    return os.environ.get("FAKE_ACP_NO_KEYRING") != "1" and script().get("keyring", True) is not False


def signed_in_here() -> bool:
    """Without a keyring the sign-in is a file in the app data folder; a fresh folder has none."""
    return has_keyring() or (app_folder() / "fake-sign-in").exists()


def save_conversation(session_id: str, history: Optional[list] = None) -> None:
    folder = store_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.pb"
    path.write_text(json.dumps(history) if history is not None else "conversation")
    if history is None:
        log("conversation_saved", path=str(path))


def load_conversation(session_id: str) -> list:
    try:
        history = json.loads((store_dir() / f"{session_id}.pb").read_text())
    except (OSError, ValueError):
        return []
    return history if isinstance(history, list) else []


class McpLink:
    """One MCP server the client gave the session, held open like agy holds it."""

    def __init__(self, server: dict) -> None:
        self.server = server
        self.session = None
        self.tools: list[str] = []
        self.schemas: list[dict] = []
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
                    self.schemas = [{"type": "function", "function": {
                        "name": t.name, "description": t.description or "",
                        "parameters": t.inputSchema or {"type": "object", "properties": {}}}} for t in listed.tools]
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
        self.api_key = False  # authenticated with a Gemini API key: no sign-in needed
        self.links: list[McpLink] = []
        self.model = ""
        self.effort = "medium"
        self.running: Optional[asyncio.Task] = None
        self.answer_to: Optional[Any] = None  # the prompt request the running turn answers
        self.cancelled = asyncio.Event()
        self.extra_steps: list = []
        self.queued: list[tuple[Any, dict]] = []
        self.mode = "default"
        self.builtins_off = False
        self.mid_count = 0
        self.meta: dict = {}
        self.prompt_text = ""
        self.last_tool_result: Optional[str] = None
        self.history: list = []  # model mode: the session's conversation
        self.steers: list[str] = []  # model mode: messages sent mid-turn, not yet in the conversation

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
            session_caps: dict[str, dict] = {"resume": {}, "close": {}, "load": {}, "list": {}}
            if conf.get("fork_supported", True):
                session_caps["fork"] = {}
            await self.reply(request_id, {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True, "audio": False,
                                                                                  "embeddedContext": True},
                                      "sessionCapabilities": session_caps,
                                      "auth": {"logout": {}}, "_meta": meta},
                "agentInfo": {"name": "Antigravity ACP Server", "version": conf.get("version", "1.5.24")},
                "authMethods": [{"id": "oauth-personal", "name": "Log in with Google"},
                                {"id": "gemini-api-key", "name": "Gemini API key"}],
            })
        elif method == "authenticate":
            log("authenticate", params=params)
            if params.get("methodId") == "gemini-api-key":
                # Like agy 1.5.26: the key comes from the environment (or _meta.apiKey).
                if os.environ.get("GEMINI_API_KEY") or (params.get("_meta") or {}).get("apiKey"):
                    self.authenticated = True
                    self.api_key = True
                    await self.reply(request_id, {})
                else:
                    await self.reply(request_id, error={"code": -32602, "message": "GEMINI_API_KEY is not set; "
                                                        "pass an API key in _meta.apiKey or set the GEMINI_API_KEY "
                                                        "environment variable."})
                return
            if conf.get("signed_in", True) in (True, "after_auth") and signed_in_here():
                self.authenticated = True
                await self.reply(request_id, {})
            else:
                await self.reply(request_id, error={"code": -32603, "message": "No browser is available here "
                                                    "(no graphical display is available to open a browser)."})
        elif method in ("session/new", "session/resume", "session/fork"):
            safe = {k: v for k, v in params.items() if k != "mcpServers"}
            servers = [{"name": s.get("name"), "type": s.get("type"), "url": s.get("url"),
                        "header_names": [h.get("name") for h in s.get("headers") or []]}
                       for s in params.get("mcpServers") or []]
            signed = conf.get("signed_in", True)
            if conf.get("refuse_key") or not self.api_key and (signed is False or not signed_in_here()
                                                               or (signed == "after_auth" and not self.authenticated)):
                log(method, params=safe, servers=servers, flags=FLAGS)
                await self.reply(request_id, error={"code": -32000, "message": "Authentication required"})
                return
            if method == "session/resume":
                log(method, params=safe, servers=servers, flags=FLAGS)
                # A conversation removed from the store (conversations clean) can't be resumed either.
                if params.get("sessionId") not in known_sessions() or \
                        not (store_dir() / f"{params.get('sessionId')}.pb").exists():
                    await self.reply(request_id, error={"code": -32002, "message": "Resource not found"})
                    return
                self.session_id = params["sessionId"]
                self.history = load_conversation(self.session_id)
            elif method == "session/fork":
                source_id = params.get("sessionId")
                if conf.get("fail_fork") or source_id not in known_sessions() or \
                        not (store_dir() / f"{source_id}.pb").exists():
                    log(method, params=safe, servers=servers, flags=FLAGS, source_session_id=source_id, failed=True)
                    await self.reply(request_id, error={"code": -32002, "message": "Resource not found"})
                    return
                self.session_id = uuid.uuid4().hex
                remember_session(self.session_id)
                self.history = load_conversation(source_id)
                log(method, params=safe, servers=servers, flags=FLAGS,
                    source_session_id=source_id, forked_session_id=self.session_id)
            else:
                log(method, params=safe, servers=servers, flags=FLAGS)
                self.session_id = uuid.uuid4().hex
                remember_session(self.session_id)
                self.history = []
            save_conversation(self.session_id, self.history if conf.get("model") else None)
            self.builtins_off = bool(params.get("disableBuiltInTools")) and conf.get("honor_disable", False)
            self.mode = conf.get("mode", "default")
            for link in self.links:
                link.stop.set()
            servers = [] if conf.get("skip_mcp") else params.get("mcpServers") or []
            self.links = [McpLink(s) for s in servers if s.get("type") == "http"]
            for link in self.links:
                await asyncio.wait_for(link.ready.wait(), 20)
            models = conf.get("models") or ["gemini-4-neon"]
            efforts = conf.get("efforts") or ["low", "medium", "high"]
            self.model = models[0]
            modes = conf.get("modes") or ["default", "accept-edits", "auto", "plan"]
            await self.reply(request_id, {
                "sessionId": self.session_id,
                "modes": {"currentModeId": self.mode, "availableModes": [{"id": m, "name": m} for m in modes]},
                "configOptions": self.config_options(models, efforts),
            })
        elif method == "session/set_mode":
            log("set_mode", params=params)
            if conf.get("refuse_set_mode"):
                await self.reply(request_id, error={"code": -32602, "message": "Invalid params"})
                return
            self.mode = params.get("modeId")
            await self.reply(request_id, {})
            await self.update({"sessionUpdate": "current_mode_update", "currentModeId": self.mode})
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
            log("prompt", text=text, images=images, running=self.running is not None and not self.running.done(),
                session=self.session_id)
            self.prompt_text = text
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
            plan = conf.get("mid_prompt", "steer")
            if isinstance(plan, list):
                mode = plan[min(self.mid_count, len(plan) - 1)] if plan else "steer"
            else:
                mode = plan
            self.mid_count += 1
            log("mid_prompt", mode=mode, text=text)
            if mode == "reject":
                await self.reply(request_id, error={"code": -32603, "message": "Internal error"})
            elif mode == "steer":
                earlier, self.answer_to = self.answer_to, request_id
                await self.reply(earlier, {"stopReason": "end_turn"})
                if conf.get("model"):
                    self.steers.append(text)
                else:
                    self.extra_steps.extend(next_turn())
            elif mode == "queue":
                self.queued.append((request_id, text))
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
        self.meta = {}
        if script().get("model"):
            self.steers = [self.prompt_text]
            self.running = asyncio.create_task(self.run([{"model_turn": True}]))
        else:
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
                if isinstance(step, dict) and step.get("model_turn"):
                    result, outcome = await self.model_turn()
                    if isinstance(outcome, dict) and "error" in outcome:
                        error = outcome["error"]
                        break
                    if isinstance(outcome, dict) and "stop" in outcome:
                        stop = outcome["stop"]
                else:
                    result = await self.step(step)
                if result == "cancelled":
                    stop = "cancelled"
                    break
                if result == "refused" and script().get("refusal_ends_turn", True):
                    # agy 1.5.24+ ends the turn right after a refused call; the model never hears of it.
                    log("turn_ended_on_refusal")
                    break
                if isinstance(step, dict) and "stop" in step:
                    stop = step["stop"]
                if isinstance(step, dict) and "meta" in step:
                    self.meta = step["meta"]
                if isinstance(step, dict) and "error" in step:
                    error = step["error"]
                    break
        finally:
            target = self.answer_to
            if error is not None:
                await self.reply(target, error=error)
            else:
                answer = {"stopReason": stop, "usage": {"inputTokens": 120, "outputTokens": 30, "totalTokens": 150}}
                if self.meta:
                    answer["_meta"] = self.meta
                await self.reply(target, answer)
            log("turn_end", stop=stop, error=error)
            if self.queued:
                request_id, self.prompt_text = self.queued.pop(0)
                self.start(request_id)

    async def wait_or_cancel(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self.cancelled.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def step(self, step: dict) -> Optional[str]:
        if "chunk" in step:  # one message chunk exactly as given (agy's own notices arrive whole)
            await self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": step["chunk"]}})
        elif "text" in step:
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
        elif "mode" in step:
            self.mode = step["mode"]
            log("mode_switched", mode=self.mode)
            await self.update({"sessionUpdate": "current_mode_update", "currentModeId": self.mode})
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
            return await self.builtin(step["builtin"], step.get("command", ""), float(step.get("seconds") or 0),
                                      int(step.get("siblings") or 0))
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

    async def model_turn(self) -> tuple[Optional[str], Optional[dict]]:
        """One prompt in model mode: ask the model, run its calls over MCP, until it answers without one."""
        import httpx

        model = script().get("model") or {}
        url = str(model.get("base_url", "")).rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {model.get('api_key') or 'fake'}"}
        for _ in range(int(model.get("max_steps", 25))):
            while self.steers:
                self.history.append({"role": "user", "content": self.steers.pop(0)})
            save_conversation(self.session_id, self.history)
            if self.cancelled.is_set():
                return "cancelled", None
            tools = [schema for link in self.links for schema in link.schemas]
            body = {"model": self.model, "messages": self.history, "tools": tools, "stream": False}
            request = asyncio.create_task(self._post(url, body, headers))
            cancel = asyncio.create_task(self.cancelled.wait())
            done, _ = await asyncio.wait({request, cancel}, return_when=asyncio.FIRST_COMPLETED)
            if request not in done:
                request.cancel()
                return "cancelled", None
            cancel.cancel()
            try:
                status, answer = request.result()
            except (httpx.HTTPError, OSError) as exc:
                log("model_failed", error=f"{type(exc).__name__}: {exc}")
                return None, {"error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}"}}
            if status == 429:
                detail = json.dumps(answer)[:300]
                notice = (f"Error 429, Message: You have exhausted your capacity. {detail}, "
                          f"Status: RESOURCE_EXHAUSTED")
                await self.step({"text": notice})
                return None, {"stop": "refusal"}
            if status >= 400:
                return None, {"error": {"code": -32603, "message": f"Internal error: model answered {status}"}}
            choice = ((answer or {}).get("choices") or [{}])[0]
            message = choice.get("message") or {}
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if reasoning:
                await self.step({"thought": reasoning})
            if message.get("content"):
                await self.step({"text": message["content"]})
            calls = message.get("tool_calls") or []
            self.history.append({"role": "assistant", "content": message.get("content") or "",
                                 **({"tool_calls": calls} if calls else {})})
            usage = (answer or {}).get("usage") or {}
            if usage.get("prompt_tokens"):
                await self.step({"usage": {"used": int(usage["prompt_tokens"]), "size": 200_000}})
            if not calls and self.steers:
                continue  # a message sent mid-turn arrived while the model answered: it goes in next
            if not calls:
                save_conversation(self.session_id, self.history)
                if choice.get("finish_reason") == "length":
                    return None, {"stop": "max_tokens"}
                return None, None
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    args = None
                if not isinstance(args, dict):
                    # agy can't run a call whose arguments aren't an object; the model hears so.
                    log("bad_arguments", name=name)
                    text = f"Error: the arguments for {name} weren't a JSON object."
                else:
                    self.last_tool_result = None
                    outcome = await self.mcp_tool(name, args)
                    if outcome == "cancelled":
                        return "cancelled", None
                    text = self.last_tool_result if self.last_tool_result is not None else \
                        "Error: the tool call failed."
                self.history.append({"role": "tool", "tool_call_id": call.get("id") or "", "content": text})
        return None, {"stop": "max_turn_requests"}

    @staticmethod
    async def _post(url: str, body: dict, headers: dict) -> tuple[int, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0)) as client:
            response = await client.post(url, json=body, headers=headers)
            try:
                return response.status_code, response.json()
            except ValueError:
                return response.status_code, {"text": response.text[:500]}

    async def mcp_tool(self, name: str, args: dict) -> Optional[str]:
        call_id = f"call-{uuid.uuid4().hex[:8]}"
        title = f"Run mcp_stimma_{name}"
        await self.update({"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "kind": "other",
                           "status": "in_progress", "rawInput": args})
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "pending"})
        choice = await self.ask(call_id, title, "other", args)
        log("permission", title=title, choice=choice)
        if choice not in ("allow", "always"):
            self.last_tool_result = "Error: the user denied this tool call."
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "in_progress"})
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        link = next((l for l in self.links if name in l.tools and l.session is not None), None)
        if link is None:
            log("tool_missing", name=name)
            self.last_tool_result = f"Error: no tool named {name}."
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "in_progress"})
        # agy 1.5 tells MCP servers the conversation a call belongs to.
        call = asyncio.create_task(link.session.call_tool(
            name, args, meta={"antigravity.google/root_conversation_id": self.session_id}))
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
            self.last_tool_result = f"Error: {type(exc).__name__}: {exc}"
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            return None
        text = "\n".join(getattr(c, "text", "") or f"[{c.type}]" for c in result.content)
        self.last_tool_result = text
        log("tool_result", name=name, is_error=bool(result.isError), text=text[:2000])
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                           "status": "failed" if result.isError else "completed",
                           "content": [{"type": "content", "content": {"type": "text", "text": text[:2000]}}]})
        return None

    async def builtin(self, name: str, command: str, seconds: float = 0.0, siblings: int = 0) -> Optional[str]:
        if self.builtins_off:
            log("builtin_unavailable", name=name)
            return None
        call_id = f"call-{uuid.uuid4().hex[:8]}"
        titles = {"run_command": "Run command", "edit_file": "Edit file", "browser": "Open browser",
                  "view_file": "Read file", "task_note": "Planning"}
        kinds = {"run_command": "execute", "edit_file": "edit", "browser": "fetch", "view_file": "read",
                 "task_note": "think"}
        raw = {"CommandLine": command} if name == "run_command" else {"path": command}
        title = titles.get(name, name)
        start = {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title,
                 "kind": kinds.get(name, "other"), "status": "in_progress", "rawInput": raw}
        if name in ("view_file", "edit_file"):
            start["locations"] = [{"path": command}]
        await self.update(start)
        if name in (script().get("pre_allowed") or []) or tool_permission() == "always-proceed":
            # agy's saved "Tool Permission" is always-proceed: it runs without asking the client.
            log("builtin_ran", name=name, asked=False)
            if seconds:
                await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "in_progress",
                                   "content": [{"type": "content", "content": {"type": "text", "text": "..."}}]})
                if await self.wait_or_cancel(seconds):
                    return "cancelled"
            log("builtin_completed", name=name)
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed"})
            return None
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "pending"})
        choice = await self.ask(call_id, title, kinds.get(name, "other"), raw)
        log("permission", title=title, builtin=name, choice=choice)
        await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "in_progress"})
        if choice in ("allow", "always"):
            log("builtin_ran", name=name)
            log("builtin_completed", name=name)
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed"})
        else:
            await self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "failed"})
            for _ in range(siblings):
                # The model's other calls in the same reply: agy 1.5.26 drops them after a refusal and
                # reports each as a new tool_call that failed, never asking about it.
                await self.update({"sessionUpdate": "tool_call", "toolCallId": f"call-{uuid.uuid4().hex[:8]}",
                                   "title": title, "kind": kinds.get(name, "other"), "status": "failed",
                                   "rawInput": raw})
            return "refused"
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


def _flags(args: list[str]) -> tuple[dict[str, str], list[str]]:
    """agy's value flags (``--settings``, ``--gemini-dir``, ``--app-data-dir``) and what is left."""
    flags: dict[str, str] = {}
    rest: list[str] = []
    i = 0
    while i < len(args):
        if args[i] in ("--settings", "--gemini-dir", "--app-data-dir") and i + 1 < len(args):
            flags[args[i]] = args[i + 1]
            i += 2
            continue
        rest.append(args[i])
        i += 1
    return flags, rest


def clean(ids: list[str]) -> int:
    conf = script()
    log("clean", ids=ids, home=os.environ.get("HOME"))
    if conf.get("clean_exit") is not None:
        print("Error: couldn't remove conversations", file=sys.stderr)
        return int(conf["clean_exit"])
    folder = Path(os.environ.get("HOME", "/nonexistent")) / ".gemini" / "antigravity-cli" / "conversations"
    for conversation in ids:
        path = folder / f"{conversation}.pb"
        if not path.exists():
            print(f'Error: conversation "{conversation}" not found', file=sys.stderr)
            return 1
        path.unlink()
    print(f"Removed {len(ids)} conversation(s).")
    return 0


def usage() -> int:
    """``agy usage --json``: SUCCESS while signed in, and the account in agy's log as agy writes it."""
    conf = script()
    if conf.get("signed_in") is not True:
        print("Error: not logged in. Sign in first.", file=sys.stderr)
        return 1
    folder = Path(os.environ.get("HOME", "/nonexistent")) / ".gemini" / "antigravity-cli" / "log"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "cli-fake.log").write_text(
        f"I applyAuthResult: email={conf.get('account', 'someone@example.com')}, ok\n")
    print(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": []}}}))
    return 0


def main(argv: list[str]) -> int:
    flags, rest = _flags(argv)
    FLAGS.update(flags)
    settings = None
    if "--settings" in flags:
        try:
            settings = json.loads(Path(flags["--settings"]).read_text())
        except (OSError, ValueError):
            settings = flags["--settings"]
    log("argv", argv=argv, env=sorted(os.environ), cwd=os.getcwd(), flags=flags, settings=settings,
        tool_permission=tool_permission() if rest[:1] == ["acp"] else None,
        env_values={k: os.environ[k] for k in ("HOME", "AGY_CLI_DISABLE_AUTO_UPDATE", "DBUS_SESSION_BUS_ADDRESS",
                                               "BROWSER") if k in os.environ})
    if rest[:1] == ["acp"]:
        asyncio.run(serve())
        return 0
    if rest[:2] == ["conversations", "clean"]:
        return clean([a for a in rest[2:] if not a.startswith("-")])
    if rest[:2] == ["conversations", "list"]:
        folder = Path(os.environ.get("HOME", "/nonexistent")) / ".gemini" / "antigravity-cli" / "conversations"
        found = sorted(p.stem for p in folder.glob("*.pb")) if folder.is_dir() else []
        print("\n".join(found) if found else "No saved conversations found.")
        return 0
    if rest[:1] == ["usage"]:
        return usage()
    if rest[:1] == ["--version"]:
        print(script().get("version", "1.5.24"))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
