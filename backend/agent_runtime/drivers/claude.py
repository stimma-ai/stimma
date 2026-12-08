"""Claude through the unmodified Claude Code program, driven by the Agent SDK.

Every session starts through ``ai_connections.claude_launch`` (the
allowlisted environment, nothing inherited) with Claude Code's own tools,
settings, skills, memory and MCP servers off: ``setting_sources=[]``,
``tools=[]``, ``strict_mcp_config``, our MCP server only, our tools
pre-allowed, a system prompt of our own, the chat's workspace as its working
directory. A session given subagents (``spec.subagents``) gets one built-in
tool, ``Agent``, to hand them work; each subagent can use only the Stimma
tools it lists, and Claude Code's own subagents, forks and background agents
stay off. A ``PreToolUse`` hook notes each call a subagent makes
(:func:`is_subagent_call`): it reaches Stimma over the chat's own MCP
connection, and a delegated task's call that needs permission waits on the
chat's card in place instead of pausing the chat. The MCP server address and token go in a file only this user can
read (``--mcp-config <path>``), never on the command line.

At start the session must show exactly our server, connected, and exactly
our tools; anything else ends the start with :class:`ToolsNotConnected`.

Each input carries our own uuid, and Claude Code runs with
``--replay-user-messages``: the echo of that uuid is the runtime's evidence
that a specific input was taken in.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import tempfile
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import AsyncIterator, Optional

from core.logging import get_logger

from ..mcp.tools import SERVER_NAME, qualified
from .base import (
    Accepted,
    Capabilities,
    Compacted,
    Compacting,
    RateLimit,
    Reasoning,
    SessionSpec,
    Started,
    Text,
    TextDelta,
    ThinkingDelta,
    ToolResultCommitted,
    ToolUse,
    TurnEnded,
    TurnInput,
)

log = get_logger(__name__)

CAPABILITIES = Capabilities(
    steer="tool_boundary", cancel_reaches_tools=True, parallel_tools="read_only", truncate_tail=True,
    compaction_events=True, image_input=True, usage="plan_windows", tools_via="mcp",
)
# The built-in tool that hands work to a subagent ("Task" before Claude Code 2.1.63; its
# init list still says "Task").
AGENT_TOOL = "Agent"
AGENT_TOOL_NAMES = frozenset({"Agent", "Task"})
# Forks copy the whole conversation with all of its tools: only our own subagents run.
NO_FORKS = "Agent(fork)"
# Calls made by a subagent, by tool_use_id, as the PreToolUse hook saw them (the newest few).
_SUBAGENT_CALLS: "OrderedDict[str, None]" = OrderedDict()
SUBAGENT_CALLS_KEPT = 2000
# Claude Code versions the runtime's checks have passed on.
TESTED_VERSIONS = ("2.1.325", "2.1.332")
MCP_CONNECT_SECONDS = 20.0
CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Stimma's "off" rung on a Claude plan model: Claude Code with thinking turned off.
THINKING_OFF_ENV = {"CLAUDE_CODE_DISABLE_THINKING": "1", "MAX_THINKING_TOKENS": "0"}


def thinking_off(thinking: Optional[bool], effort: Optional[str]) -> bool:
    """Whether a session runs with thinking off: asked for outright, or the "off" effort."""
    return thinking is False or effort == "off"


class ToolsNotConnected(RuntimeError):
    """Claude Code started without exactly Stimma's tools attached."""


class SessionLost(RuntimeError):
    """The Claude Code process ended or stopped answering."""


def _user_message(item: TurnInput) -> dict:
    content: list[dict] = []
    for image in item.images:
        content.append({"type": "image", "source": {"type": "base64", "media_type": image.get("media_type", "image/jpeg"),
                                                    "data": image["data"]}})
    content.append({"type": "text", "text": item.text})
    message = {"type": "user", "uuid": item.uid, "session_id": "default", "parent_tool_use_id": None,
               "message": {"role": "user", "content": content}}
    if item.opens_turn:
        # Text we assembled: delivered as written (no @path expansion). A steer is
        # the user's own words and must stay a user message, so it never sets this.
        message["client_composed"] = True
    return message


async def _one(message: dict):
    yield message


def thinking_disabled_env(declared_env: dict[str, str], model: Optional[str]) -> dict[str, str]:
    """Return a Claude Code launch environment with thinking disabled.

    Claude Code 2.1.x strips ``thinking`` from the API request body when
    ``CLAUDE_CODE_DISABLE_THINKING=1`` (keep ``MAX_THINKING_TOKENS=0`` for older builds).
    On Claude Haiku 4+/5+, omitting ``thinking`` still lets the server run adaptive
    thinking (~12-20s / 2k-4k thinking tokens), whereas sending
    ``thinking: {"type": "disabled"}`` via ``CLAUDE_CODE_EXTRA_BODY`` actually disables it.
    (Sonnet 5.5, Fable, and Opus reject ``thinking.type.disabled`` with HTTP 400, so
    restrict this override strictly to Haiku 4+/5+.)
    """
    env = {
        **declared_env,
        **THINKING_OFF_ENV,
    }
    model_lower = (model or "").lower()
    if "haiku" in model_lower and "claude-3" not in model_lower and "haiku-3" not in model_lower:
        raw_extra = env.get("CLAUDE_CODE_EXTRA_BODY")
        extra_body: dict = {}
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra_body = parsed
            except ValueError:
                extra_body = {}
        if "thinking" not in extra_body:
            extra_body["thinking"] = {"type": "disabled"}
            env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(extra_body, separators=(",", ":"))
    return env


class ClaudeSession:
    capabilities = CAPABILITIES

    def __init__(self, spec: SessionSpec) -> None:
        self.spec = spec
        self.client = None
        self.session_id: Optional[str] = spec.resume
        self.version: Optional[str] = None
        self._config_dir: Optional[Path] = None
        self._stderr: list[str] = []
        self._inventory_checked = False
        # The latest top-level request's prompt size: what the conversation fills of the window now.
        # (The result's usage sums every request in the turn, so it can't say this.)
        self._context: Optional[int] = None
        self._window = 0  # the model's window, as Claude Code last reported it

    # -- lifecycle ----------------------------------------------------------

    def _write_mcp_config(self) -> str:
        self._config_dir = Path(tempfile.mkdtemp(prefix="stimma-claude-"))
        os.chmod(self._config_dir, 0o700)
        path = self._config_dir / "mcp.json"
        config = {"mcpServers": {SERVER_NAME: {"type": "http", "url": self.spec.mcp_url,
                                               "headers": {"Authorization": f"Bearer {self.spec.mcp_token}"}}}}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(config, handle)
        return str(path)

    def _launch_env(self) -> dict[str, str]:
        if thinking_off(self.spec.thinking, self.spec.effort):
            return thinking_disabled_env(self.spec.declared_env, self.spec.model)
        return self.spec.declared_env

    def options(self):
        from claude_agent_sdk import ClaudeAgentOptions

        spec = self.spec
        # A name of its own: otherwise Claude Code spends a model request naming the session.
        extra: dict[str, Optional[str]] = {"replay-user-messages": None, "name": "Stimma"}
        if not spec.persist:
            extra["no-session-persistence"] = None
        kwargs = dict(
            cli_path=spec.program,
            cwd=spec.cwd,
            setting_sources=[],
            tools=[],
            skills=[],
            strict_mcp_config=True,
            mcp_servers=self._write_mcp_config() if spec.mcp_url else {},
            allowed_tools=[qualified(n) for n in spec.tool_names] if spec.mcp_url else [],
            system_prompt=spec.system_prompt,
            extra_args=extra,
            stderr=self._stderr_line,
        )
        if spec.subagents:
            kwargs.update(_subagent_options(spec))
        if spec.model:
            kwargs["model"] = spec.model
        if thinking_off(spec.thinking, spec.effort):
            kwargs["thinking"] = {"type": "disabled"}
            kwargs["effort"] = "low"
        elif spec.effort in CLAUDE_EFFORTS:
            kwargs["effort"] = spec.effort
        if spec.max_turns:
            kwargs["max_turns"] = spec.max_turns
        if spec.stream_deltas:
            kwargs["include_partial_messages"] = True
        if spec.resume:
            kwargs["resume"] = spec.resume
            if spec.resume_at:
                kwargs["resume_session_at"] = spec.resume_at
            if spec.drop_turn:
                kwargs["resume_drops_turn"] = spec.drop_turn
            if spec.fork:
                kwargs["fork_session"] = True
        return ClaudeAgentOptions(**kwargs)

    def _stderr_line(self, line: str) -> None:
        self._stderr.append(line)
        del self._stderr[:-50]

    async def start(self) -> None:
        """Start Claude Code and check its inventory. Any failure (or a cancel) leaves nothing behind."""
        from ai_connections import claude_launch

        try:
            self.client = claude_launch.client(self.options(), self._launch_env())
            await self.client.connect()
            info = await self.client.get_server_info() or {}
            self.version = str(info.get("claude_code_version") or "") or None
            await self._check_servers()
        except BaseException:
            # The process and the temporary MCP config file go with the failed start.
            await asyncio.shield(self.close())
            raise

    async def _check_servers(self) -> None:
        if not self.spec.mcp_url:
            status = await self.client.get_mcp_status()
            servers = status.get("mcpServers") or []
            if servers:
                raise ToolsNotConnected(f"unexpected MCP servers: {[s.get('name') for s in servers]}")
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MCP_CONNECT_SECONDS
        while True:
            status = await self.client.get_mcp_status()
            servers = status.get("mcpServers") or []
            names = [s.get("name") for s in servers]
            if names != [SERVER_NAME]:
                raise ToolsNotConnected(f"unexpected MCP servers: {names}")
            state = servers[0].get("status")
            if state == "connected":
                return
            if state not in ("pending", "connecting") or loop.time() > deadline:
                raise ToolsNotConnected(f"Stimma's tools are {state or 'missing'}")
            await asyncio.sleep(0.2)

    def check_init(self, data: dict) -> None:
        """The session's own inventory: our server only, connected, our tools only (plus Agent, given subagents)."""
        servers = data.get("mcp_servers") or []
        if self.spec.mcp_url:
            if [(s.get("name"), s.get("status")) for s in servers] != [(SERVER_NAME, "connected")]:
                raise ToolsNotConnected(f"servers {servers}")
            expected = {qualified(n) for n in self.spec.tool_names}
        else:
            if servers:
                raise ToolsNotConnected(f"servers {servers}")
            expected = set()
        tools = set(data.get("tools") or [])
        built_in = tools - expected
        if self.spec.subagents and len(built_in) == 1 and built_in <= AGENT_TOOL_NAMES:
            tools -= built_in
        if tools != expected:
            raise ToolsNotConnected(f"tools differ: missing {sorted(expected - tools)}, extra {sorted(tools - expected)}")
        self._inventory_checked = True

    async def turn_check(self) -> None:
        """At each turn start: our server is still connected."""
        if self.client is None:
            raise SessionLost("no session")
        await self._check_servers()

    async def send(self, item: TurnInput) -> None:
        if self.client is None:
            raise SessionLost("no session")
        await self.client.query(_one(_user_message(item)))

    async def interrupt(self) -> None:
        if self.client is not None:
            with suppress(Exception):
                await asyncio.wait_for(self.client.interrupt(), 10)

    async def close(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            with suppress(Exception):
                await asyncio.wait_for(client.disconnect(), 10)
        if self._config_dir is not None:
            shutil.rmtree(self._config_dir, ignore_errors=True)
            self._config_dir = None
        if not self.spec.persist and self.session_id and self.session_id != self.spec.resume:
            with suppress(Exception):
                from ai_connections import claude_launch
                from .. import sessions
                config = sessions.config_dir(claude_launch.environment(self.spec.declared_env))
                sessions.remove_files(sessions.transcript_files(config, self.spec.cwd, self.session_id))

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr[-10:])

    # -- events -------------------------------------------------------------

    async def events(self) -> AsyncIterator:
        """Driver events until the process ends; the caller stops reading when it wants."""
        from claude_agent_sdk import (
            AssistantMessage,
            RateLimitEvent,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ThinkingBlock,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )
        from claude_agent_sdk.types import StreamEvent

        if self.client is None:
            raise SessionLost("no session")
        async for message in self.client.receive_messages():
            if isinstance(message, StreamEvent):
                if not message.parent_tool_use_id:
                    raw = message.event or {}
                    if raw.get("type") == "content_block_delta":
                        delta = raw.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            yield TextDelta(text=str(delta["text"]))
                        elif delta.get("type") == "thinking_delta" and self.spec.stream_deltas:
                            yield ThinkingDelta()
            elif isinstance(message, SystemMessage):
                if message.subtype == "init":
                    data = message.data
                    self.session_id = data.get("session_id") or self.session_id
                    self.version = data.get("claude_code_version") or self.version
                    if not self._inventory_checked:
                        self.check_init(data)
                    yield Started(session_id=self.session_id or "", version=self.version or "",
                                  tools=list(data.get("tools") or []), servers=list(data.get("mcp_servers") or []))
                elif message.subtype == "status":
                    # "compacting" opens a compaction; a failed one ends with compact_result
                    # "failed" (a stop mid-compaction reports that too), a good one with the boundary.
                    data = message.data
                    if data.get("status") == "compacting":
                        yield Compacting()
                    elif data.get("compact_result") == "failed":
                        yield Compacted(trigger="auto", failed=str(data.get("compact_error") or "failed"))
                elif message.subtype == "compact_boundary":
                    meta = message.data.get("compact_metadata") or {}
                    post = _int_or_none(meta.get("post_tokens"))
                    if post:
                        self._context = post
                    yield Compacted(trigger=str(meta.get("trigger") or "auto"),
                                    pre_tokens=_int_or_none(meta.get("pre_tokens")), post_tokens=post)
            elif isinstance(message, UserMessage):
                if message.uuid:
                    # Our inputs come back by the uuid we gave them; the actor
                    # ignores uuids it didn't send (Claude Code's own messages).
                    yield Accepted(uid=message.uuid)
                if isinstance(message.content, list):
                    for block in message.content:
                        if isinstance(block, ToolResultBlock):
                            yield ToolResultCommitted(tool_use_id=block.tool_use_id, is_error=bool(block.is_error),
                                                      text=_text_of(block.content))
            elif isinstance(message, AssistantMessage):
                if message.parent_tool_use_id:
                    continue
                if message.usage:
                    self._context = _prompt_size(message.usage) or self._context
                for block in message.content:
                    if isinstance(block, ThinkingBlock) and block.thinking:
                        yield Reasoning(text=block.thinking)
                    elif isinstance(block, TextBlock) and block.text and not message.error:
                        # A message with ``error`` is Claude Code's "API Error: ..." stand-in, not a reply:
                        # the turn's result carries the same failure, which becomes the error card.
                        yield Text(text=block.text, message_id=message.message_id, anchor=message.uuid)
                    elif isinstance(block, ToolUseBlock):
                        yield ToolUse(tool_use_id=block.id, name=block.name)
            elif isinstance(message, RateLimitEvent):
                info = message.rate_limit_info
                yield RateLimit(status=info.status, resets_at=info.resets_at, kind=info.rate_limit_type,
                                utilization=getattr(info, "utilization", None))
            elif isinstance(message, ResultMessage):
                self.session_id = message.session_id or self.session_id
                usage = dict(message.usage or {})
                if self._context:
                    usage["context_tokens"] = self._context
                self._window = _context_window(message.model_usage) or self._window
                if self._window:
                    usage["context_window"] = self._window
                yield TurnEnded(
                    session_id=message.session_id, subtype=message.subtype, is_error=bool(message.is_error),
                    result=message.result, taken_in=getattr(message, "user_message_uuids", None),
                    usage=usage, model_usage=message.model_usage,
                    api_error_status=getattr(message, "api_error_status", None),
                    terminal_reason=getattr(message, "terminal_reason", None), duration_ms=message.duration_ms,
                )


def is_subagent_call(tool_use_id: Optional[str]) -> bool:
    """Whether a call was made by one of a session's subagents (a delegated task), not its main agent."""
    return bool(tool_use_id) and tool_use_id in _SUBAGENT_CALLS


async def _note_subagent_call(input_data: dict, tool_use_id: Optional[str], context) -> dict:
    """PreToolUse: Claude Code names the subagent a call comes from (``agent_id``), before the call reaches us."""
    if input_data.get("agent_id") and tool_use_id:
        _SUBAGENT_CALLS[tool_use_id] = None
        while len(_SUBAGENT_CALLS) > SUBAGENT_CALLS_KEPT:
            _SUBAGENT_CALLS.popitem(last=False)
    return {}


def _subagent_options(spec: SessionSpec) -> dict:
    """Claude Code's Agent tool and nothing else built in, for our subagents only."""
    from claude_agent_sdk import AgentDefinition, HookMatcher

    agents = {
        name: AgentDefinition(
            description=sub.description, prompt=sub.prompt, tools=[qualified(n) for n in sub.tool_names],
            model="inherit", maxTurns=sub.max_turns, background=False,
        )
        for name, sub in spec.subagents.items()
    }
    return {"tools": [AGENT_TOOL], "agents": agents, "disallowed_tools": [NO_FORKS],
            "allowed_tools": [qualified(n) for n in spec.tool_names] + [AGENT_TOOL],
            "hooks": {"PreToolUse": [HookMatcher(matcher=None, hooks=[_note_subagent_call])]}}


def _int_or_none(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _prompt_size(usage: dict) -> int:
    return sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _context_window(model_usage: Optional[dict]) -> int:
    """The main model's window as Claude Code reports it (the largest one: subagent models never exceed it)."""
    return max((int((u or {}).get("contextWindow") or 0) for u in (model_usage or {}).values()), default=0)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def image_input(media_type: str, raw: bytes) -> dict:
    return {"media_type": media_type, "data": base64.b64encode(raw).decode()}
