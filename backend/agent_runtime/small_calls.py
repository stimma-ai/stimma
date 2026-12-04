"""Model calls outside a chat turn ("small calls") on the Claude and Antigravity plans.

Chat titles, quick tasks, the tool screen's assistant, Fluent, Improve and the
rest go through ``llm.llm_completion``. On a ChatGPT plan, an API key, a local
server or Stimma Cloud that is one HTTP request. A Claude or Antigravity plan
has no API Stimma may call: each small call is a session of the plan's own
program, started the way chats start it.

Claude: one Agent SDK session through ``ai_connections.claude_launch`` (the
allowlisted environment plus the connection's declared variables and the
fixed chat-session ones), with Claude Code's own tools, settings, skills and
MCP servers off (``setting_sources=[]``, ``tools=[]``, strict MCP config and
no servers), one turn, the caller's system prompt in place of Claude Code's,
and the slot's model and effort. A single call runs with
``--no-session-persistence``; a thread's session is kept so it can be resumed.

Antigravity: one ACP session through the chat driver's ``AcpSession`` (same
launch, ask-first mode, every one of agy's own tools refused), with no MCP
servers and the slot's Gemini model; a single call's conversation is removed
from agy's store when it ends.

Each call is one of two things, and Stimma never replays a conversation into a
plan's session:

- One self-contained message: system messages become the system prompt and the
  user message is the prompt, in a fresh session.
- The next turn of a thread (``llm_threads``): the thread's first call opens a
  session the program keeps; each later call resumes it and sends only what is
  new (what follows the last assistant turn).

Outside a thread, a message list with an assistant or tool turn is refused
(``ReplayRefused``), whoever sends it. Images in the messages go along as
images. A caller that offers tools (the tool screen's assistant)
gets them described in the system prompt; the model writes each call as a
``<tool_call>`` block, read back into ordinary tool calls (one more try when a
block can't be read). Structured output stays what it is for every model: the
caller's prompt asks for JSON and the caller parses the text.

Every call (each turn of a thread, too) takes its turn from ``plan_pacing`` (a few at once per plan, a
modest start rate, people ahead of background work, a pause after a plan
limit), so a fan-out (Fluent, ``llm_complete_batch``) never starts a crowd of
sessions. A call that fails ends with ``PlanCallError``, an
``LLMUnavailableError`` carrying the same typed error a chat turn shows (plan
limit with its reset time, signed out, not installed, model unavailable, busy).
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from core.logging import get_logger
import llm_threads
from llm import FinishReason, LLMResponse, ToolCall, Usage
from llm_resolver import LLMUnavailableError
from llm_threads import Thread, ThreadLost

from . import errors, plan_pacing

log = get_logger(__name__)

PLAN_KINDS = ("claude", "antigravity")
# Longest a small call may take, waiting excluded: a wedged program never holds a slot for good.
CALL_SECONDS = 300.0
CLEANUP_SECONDS = 60.0
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
PLAN_NAMES = {"claude": "Claude", "antigravity": "Antigravity"}

_STATUS = {"plan_limit": 429, "signed_out": 401, "llm_plan_not_ready": 400, "model_unavailable": 400,
           "harness_unsafe": 400, "harness_outdated": 400}


class PlanCallError(LLMUnavailableError):
    """A small call on a plan ended with a typed error (``error``, the same one a chat turn shows)."""

    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.message, code=error.error_type, status_code=_STATUS.get(error.error_type, 503))
        self.error = error
        self.resets_at = error.resets_at
        # The (code, copy) pair the provider-error classifier reads.
        self.plan_error = (error.error_type, error.message)


def handles(config: Any) -> bool:
    """True when ``config`` resolves to a plan this module runs."""
    return getattr(config, "provider_kind", None) in PLAN_KINDS


# ---------------------------------------------------------------------------
# One prompt from a caller's messages
# ---------------------------------------------------------------------------

TOOLS_SECTION = """\
# Tools

You can use the tools listed below. To call one, write a block like this in your reply, \
one block per call, with the arguments as a JSON object:

<tool_call>{"name": "tool_name", "arguments": {"argument": "value"}}</tool_call>

The calls run after your reply ends and their results come back to you. Call only the \
tools listed here, and only when the request needs them.

<tools>
{tools}
</tools>"""

RETRY_NOTE = ("Your last reply had a <tool_call> block that couldn't be read. Reply again, writing each call "
              "as <tool_call>{\"name\": ..., \"arguments\": {...}}</tool_call> with valid JSON and a tool name "
              "from the list.")

_DATA_URL = re.compile(r"^data:(?P<type>image/[A-Za-z0-9.+-]+);base64,(?P<data>.+)$", re.S)


@dataclass
class Rendered:
    system: str
    text: str
    images: list[dict] = field(default_factory=list)  # {"media_type", "data" (base64)}


def _image_of(block: dict) -> Optional[dict]:
    """``{"media_type", "data"}`` from an OpenAI ``image_url`` or Anthropic ``image`` block (data only)."""
    if block.get("type") == "image_url":
        url = block.get("image_url")
        url = url.get("url") if isinstance(url, dict) else url
        found = _DATA_URL.match(str(url or ""))
        return {"media_type": found.group("type"), "data": found.group("data")} if found else None
    if block.get("type") == "image":
        source = block.get("source") or {}
        if source.get("type") == "base64" and source.get("data"):
            return {"media_type": source.get("media_type") or "image/jpeg", "data": source["data"]}
    return None


def _text_and_images(content: Any, images: list[dict]) -> str:
    """A message's text, with ``[image N]`` where each image was (the images go to ``images``)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
            continue
        image = _image_of(block)
        if image is not None:
            images.append(image)
            parts.append(f"[image {len(images)}]")
        elif block.get("type") in ("image_url", "image"):
            log.info("small call: an image that isn't inline data was left out")
    return "\n".join(p for p in parts if p)


def _tool_specs(tools: list[dict]) -> str:
    specs = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) and "function" in tool else tool
        if not isinstance(function, dict) or not function.get("name"):
            continue
        specs.append({"name": function["name"], "description": function.get("description") or "",
                      "parameters": function.get("parameters") or {"type": "object", "properties": {}}})
    return json.dumps(specs, ensure_ascii=False, indent=2)


def tool_names(tools: Optional[list[dict]]) -> set[str]:
    names = set()
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) and "function" in tool else tool
        if isinstance(function, dict) and function.get("name"):
            names.add(str(function["name"]))
    return names


class ReplayRefused(RuntimeError):
    """A caller sent a conversation to a plan outside a thread: a programming error, never sent."""


def _replays(turns: list[dict]) -> bool:
    return any(m.get("role") not in ("user", None) for m in turns)


def render(messages: list[dict], tools: Optional[list[dict]] = None, *, new_only: bool = False) -> Rendered:
    """One system prompt and one prompt from a caller's chat messages.

    ``new_only``: the next turn of a thread, only what follows the last assistant
    turn (a user message, or the results of the tool calls it made). Otherwise
    the messages are one self-contained request; one with an assistant or tool
    turn is refused (``ReplayRefused``)."""
    images: list[dict] = []
    system_parts = []
    turns = []
    for message in messages:
        role = message.get("role")
        if role in ("system", "developer"):
            text = _text_and_images(message.get("content"), [])
            if text.strip():
                system_parts.append(text.strip())
        else:
            turns.append(message)
    if tools:
        system_parts.append(TOOLS_SECTION.replace("{tools}", _tool_specs(tools)))
    system = "\n\n".join(system_parts)

    names: dict[str, str] = {}
    if new_only:
        last = max((i for i, m in enumerate(turns) if m.get("role") == "assistant"), default=-1)
        for call in (turns[last].get("tool_calls") or []) if last >= 0 else []:
            names[str(call.get("id") or "")] = str((call.get("function") or {}).get("name") or "")
        turns = turns[last + 1:]
        if not turns:
            raise ReplayRefused("a thread's next turn has nothing new to send")
    elif _replays(turns):
        raise ReplayRefused("a plan takes one self-contained message, or the next turn of a thread "
                            "(llm_threads.using); never a conversation")

    if len(turns) == 1 and turns[0].get("role") in ("user", None):
        return Rendered(system=system, text=_text_and_images(turns[0].get("content"), images), images=images)
    # Several user messages, or a thread's tool results: in order, one after another.
    blocks = []
    for message in turns:
        text = _text_and_images(message.get("content"), images).strip()
        if message.get("role") == "tool":
            name = message.get("name") or names.get(str(message.get("tool_call_id") or ""), "")
            blocks.append(f'<tool_result name="{name}">\n{text}\n</tool_result>')
        elif text:
            blocks.append(text)
    return Rendered(system=system, text="\n\n".join(blocks), images=images)


def read_reply(text: str, offered: set[str]) -> tuple[str, list[ToolCall], bool]:
    """(content, tool calls, unreadable) from the model's text: ``<tool_call>`` blocks become calls."""
    from .drivers.repair import has_markup, parse_markup

    if not offered or not has_markup(text):
        return text, [], False
    content, parts = parse_markup(text, offered)
    if not parts:
        return text, [], True
    calls = [ToolCall(id=part.tool_call_id, name=part.tool_name, arguments=json.dumps(part.args, ensure_ascii=False))
             for part in parts]
    return content, calls, False


# ---------------------------------------------------------------------------
# Taking turns
# ---------------------------------------------------------------------------

_cleanups: set[asyncio.Task] = set()
# A kept session whose last process is still shutting down (session id -> done when it has exited).
# Resuming it, or removing it, waits for that first.
_closing: dict[str, asyncio.Future] = {}
peak = plan_pacing.peak  # most small calls seen running at once, per plan (for tests and the probe)


@dataclass
class Reply:
    text: str = ""
    thinking: str = ""
    usage: dict = field(default_factory=dict)
    model: str = ""
    queued_ms: int = 0  # waiting for the plan's slot
    start_ms: int = 0  # finding and starting the program, up to ready for the prompt
    model_ms: int = 0  # the prompt sent, up to the answer
    session_id: str = ""  # the plan's own session id (kept only in a thread)
    store: str = ""  # where a kept session lives: Claude Code's config dir, or agy's store (its json)
    # Ends the session (process, temporary files, agy's conversation). Run after the answer is
    # handed back, while the call still holds its slot.
    cleanup: Optional[Callable[[], Awaitable[None]]] = None


class ThreadLostError(PlanCallError, ThreadLost):
    """A thread's session couldn't be resumed (gone from the plan's store, or it failed to start again).

    The thread is empty now: the caller's next call opens a new one with one
    self-contained message."""


# Errors resuming a session that mean it can't go on; a plan limit, a sign-out or a busy plan leave it be.
_LOST = frozenset({"harness_error", "model_unavailable"})


async def complete(config: Any, messages: list[dict], *, tools: Optional[list[dict]] = None,
                   thinking: Optional[dict] = None, thread: Optional[Thread] = None, **_ignored: Any) -> LLMResponse:
    """One small call on the plan ``config`` resolves to, as an ``LLMResponse``.

    In a thread (``thread``, else ``llm_threads.current()``) that goes on, only
    what follows the last assistant turn is sent, resuming the thread's session;
    otherwise the messages must be one self-contained request, and in a thread
    the session they open is kept for its next turn."""
    kind = str(getattr(config, "provider_kind", ""))
    thread = thread if thread is not None else llm_threads.current()
    resuming = thread is not None and thread.continues(config)
    if thread is not None and not resuming and thread.held:
        thread.end()   # another model, or started over: that conversation is done
    rendered = render(messages, tools, new_only=resuming)
    offered = tool_names(tools)
    began = time.monotonic()
    reply = await _call(kind, config, rendered, thread=thread)
    content, calls, unreadable = read_reply(reply.text, offered)
    if unreadable:
        log.info("small call: a tool call couldn't be read; asking once more", kind=kind)
        if thread is not None:   # the thread's next turn: the note alone
            again = Rendered(system=rendered.system, text=RETRY_NOTE)
        else:
            again = Rendered(system=rendered.system, text=f"{rendered.text}\n\n{RETRY_NOTE}", images=rendered.images)
        retry = await _call(kind, config, again, thread=thread)
        content, calls, unreadable = read_reply(retry.text, offered)
        if unreadable:
            content = retry.text  # the model's words, as they are
        retry.start_ms += reply.start_ms
        retry.model_ms += reply.model_ms
        reply = retry
    elapsed = time.monotonic() - began
    usage = Usage(
        prompt_tokens=int(reply.usage.get("input_tokens") or 0),
        completion_tokens=int(reply.usage.get("output_tokens") or 0),
        reasoning_tokens=int(reply.usage.get("reasoning_tokens") or 0),
        cache_creation_input_tokens=int(reply.usage.get("cache_creation_input_tokens") or 0),
        cache_read_input_tokens=int(reply.usage.get("cache_read_input_tokens") or 0),
    )
    usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
    response = LLMResponse(
        content=content.strip(), thinking=reply.thinking.strip() or None, tool_calls=calls,
        finish_reason=FinishReason.TOOL_CALLS if calls else FinishReason.STOP, usage=usage,
        model=reply.model or str(getattr(config, "model", "") or ""), elapsed_seconds=elapsed,
    )
    if usage.completion_tokens and elapsed > 0:
        response.tokens_per_second = usage.completion_tokens / elapsed
    response.timings = {"queued_ms": reply.queued_ms, "start_ms": reply.start_ms,
                        "model_ms": reply.model_ms, "total_ms": int(elapsed * 1000)}
    return response


async def settled(session_id: str) -> None:
    """Wait until the last process of kept session ``session_id`` has exited (at once if none runs)."""
    while True:
        pending = _closing.get(session_id)
        if pending is None or pending.done():
            return
        if pending.get_loop() is not asyncio.get_running_loop():
            _closing.pop(session_id, None)   # left by a loop that's gone
            return
        await asyncio.shield(pending)


def _closing_from_now(session_id: str) -> Callable[[], None]:
    """Mark ``session_id``'s process as running until the returned callback says it has exited."""
    if not session_id:
        return lambda: None
    future = asyncio.get_running_loop().create_future()
    _closing[session_id] = future

    def exited() -> None:
        if not future.done():
            future.set_result(None)
        if _closing.get(session_id) is future:
            del _closing[session_id]

    return exited


async def _call(kind: str, config: Any, rendered: Rendered, *, thread: Optional[Thread] = None) -> Reply:
    """One session (or one turn of a thread's), inside the plan's slot, held until it is cleaned up.

    Each call takes its own turn from the plan's pacing: a thread holds nothing between turns.
    A thread's turn starts only once its session's previous process has exited."""
    run = {"claude": _claude_call, "antigravity": _agy_call}.get(kind)
    if run is None:
        raise PlanCallError(errors.TurnError("llm_plan_not_ready", "This plan can't answer here."))
    resume = thread.session_id if thread is not None and thread.held else None
    exited: Callable[[], None] = lambda: None
    if resume:
        await settled(resume)
        exited = _closing_from_now(resume)
    try:
        queued_ms = await plan_pacing.acquire(kind)
    except BaseException:
        exited()
        raise
    reply: Optional[Reply] = None
    outcome = "error"
    try:
        reply = await asyncio.wait_for(run(config, rendered, resume=resume, keep=thread is not None), CALL_SECONDS)
        if thread is not None and not resume:
            exited = _closing_from_now(reply.session_id)
        outcome = "ok"
        reply.queued_ms = queued_ms
        if thread is not None:
            if resume:
                thread.turns += 1
            else:
                thread.opened(kind, str(getattr(config, "model", "") or ""), reply.session_id, reply.store,
                              llm_threads.connection_of(config))
        return reply
    except asyncio.TimeoutError:
        outcome = "timeout"
        name = PLAN_NAMES.get(kind, kind)
        raise PlanCallError(errors.TurnError("llm_provider_unavailable",
                                             f"{name} took too long to answer. Try again.", raw="small call timeout"))
    except PlanCallError as exc:
        outcome = exc.code
        plan_pacing.note(kind, exc)
        if resume and exc.code in _LOST and thread is not None:
            outcome = "thread lost"
            thread.end()
            log.info("a thread's session couldn't be resumed; the next call opens a new one", kind=kind)
            raise ThreadLostError(exc.error) from None
        raise
    finally:
        log.info("plan small call", kind=kind, model=str(getattr(config, "model", "")), outcome=outcome,
                 queued_ms=queued_ms, start_ms=reply.start_ms if reply else None,
                 model_ms=reply.model_ms if reply else None, thread=bool(thread), resumed=bool(resume))
        cleanup = reply.cleanup if reply is not None else None
        if cleanup is None:
            exited()
            plan_pacing.release(kind)
        else:
            task = asyncio.get_running_loop().create_task(_clean(kind, cleanup, exited))
            _cleanups.add(task)
            task.add_done_callback(_cleanups.discard)


async def _clean(kind: str, cleanup: Callable[[], Awaitable[None]], exited: Callable[[], None] = lambda: None) -> None:
    began = time.monotonic()
    try:
        await asyncio.wait_for(cleanup(), CLEANUP_SECONDS)
    except Exception as exc:  # noqa: BLE001 - logged; the slot is released either way
        log.warning("small call cleanup failed", kind=kind, error=type(exc).__name__)
    finally:
        log.debug("plan small call cleaned up", kind=kind, cleanup_ms=int((time.monotonic() - began) * 1000))
        exited()
        plan_pacing.release(kind)


async def drain() -> None:
    """Wait for every small call's cleanup (tests, shutdown)."""
    while _cleanups:
        await asyncio.gather(*list(_cleanups), return_exceptions=True)


def _provider(config: Any):
    """The plan connection the config came from (its declared variables)."""
    route = str(getattr(config, "model_route_id", "") or "")
    provider_id = route.split(":", 1)[0] if ":" in route else ""
    kind = getattr(config, "provider_kind", None)
    providers = _providers()
    return (next((p for p in providers if p.id == provider_id), None)
            or next((p for p in providers if p.kind == kind and not p.deleted_at), None))


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


# ---------------------------------------------------------------------------
# Claude: one Claude Code session
# ---------------------------------------------------------------------------


def claude_options(program: str, cwd: str, system: str, model: str, effort: Optional[str], stderr=None, *,
                   resume: Optional[str] = None, keep: bool = False, session_id: Optional[str] = None):
    """The session options of a small call on Claude (see the module docstring).

    ``keep``: a thread's session, kept by Claude Code for its next turn, under
    ``session_id`` (Claude Code's documented ``--session-id``) so it is known
    before anything is sent; ``resume``: that next turn."""
    from claude_agent_sdk import ClaudeAgentOptions

    kwargs: dict[str, Any] = dict(
        cli_path=program,
        cwd=cwd,
        setting_sources=[],
        tools=[],
        skills=[],
        strict_mcp_config=True,
        mcp_servers={},
        system_prompt=system,
        # A name of its own: otherwise Claude Code spends a model request naming the session.
        extra_args={"name": "Stimma"} if keep or resume else {"no-session-persistence": None, "name": "Stimma"},
        max_turns=1,
    )
    if resume:
        kwargs["resume"] = resume
    elif keep and session_id:
        kwargs["session_id"] = session_id
    if model:
        kwargs["model"] = model
    if effort in CLAUDE_EFFORTS:
        kwargs["effort"] = effort
    if stderr is not None:
        kwargs["stderr"] = stderr
    return ClaudeAgentOptions(**kwargs)


def _claude_message(rendered: Rendered) -> dict:
    content: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": i["media_type"],
                                                        "data": i["data"]}} for i in rendered.images]
    content.append({"type": "text", "text": rendered.text})
    # Text Stimma assembled: delivered as written (no @path expansion).
    return {"type": "user", "uuid": str(uuid.uuid4()), "session_id": "default", "parent_tool_use_id": None,
            "message": {"role": "user", "content": content}, "client_composed": True}


async def _one(message: dict):
    yield message


async def _claude_call(config: Any, rendered: Rendered, *, resume: Optional[str] = None, keep: bool = False) -> Reply:
    began = time.monotonic()
    from claude_agent_sdk import AssistantMessage, RateLimitEvent, ResultMessage, TextBlock, ThinkingBlock

    from ai_connections import claude_launch
    from ai_connections.claude import provider as claude

    located = await claude.locate()
    if located is None:
        raise PlanCallError(errors.not_installed())
    provider = _provider(config)
    declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    stderr: list[str] = []

    def _keep_line(line: str) -> None:
        stderr.append(line)
        del stderr[:-20]

    fresh = keep and not resume  # a thread's first turn: its session is kept from here on
    session_id = str(uuid.uuid4()) if fresh else None
    options = claude_options(str(located.path), str(claude.workdir()), rendered.system,
                             str(getattr(config, "model", "") or ""), getattr(config, "reasoning_level", None),
                             _keep_line, resume=resume, keep=keep, session_id=session_id)
    reply = Reply(model=str(getattr(config, "model", "") or ""))
    if keep or resume:
        from .sessions import config_dir

        # Where Claude Code keeps it: Stimma's own config dir when isolated, else the user's.
        reply.store = config_dir(claude_launch.environment(declared))
    if fresh:
        # Listed before anything is sent: a first turn that fails, times out or is cancelled
        # still leaves a session behind, and it is removed like any other.
        reply.session_id = session_id
        remember_thread(session_id, reply.store, "claude")
    client = claude_launch.client(options, declared)

    async def close() -> None:
        with suppress(Exception):
            await asyncio.wait_for(client.disconnect(), 10)

    try:
        try:
            await client.connect()
        except claude_launch.EnvironmentNotReplaced:
            raise
        except Exception as exc:  # noqa: BLE001 - the program didn't start: a typed error
            raise PlanCallError(errors.TurnError("harness_error", "Claude Code didn't start. Try again.",
                                                 raw=f"{type(exc).__name__}: {exc} {' '.join(stderr)}"[:500]))
        reply.start_ms = _ms(began)
        asked = time.monotonic()
        await client.query(_one(_claude_message(rendered)))
        texts: list[str] = []
        thoughts: list[str] = []
        limit_hit, resets_at = False, None
        result = None
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text:
                        texts.append(block.text)
                    elif isinstance(block, ThinkingBlock) and block.thinking:
                        thoughts.append(block.thinking)
                if getattr(message, "model", None):
                    reply.model = str(message.model)
            elif isinstance(message, RateLimitEvent):
                info = message.rate_limit_info
                if info.status == "rejected":
                    limit_hit, resets_at = True, info.resets_at
            elif isinstance(message, ResultMessage):
                result = message
        reply.model_ms = _ms(asked)
        if result is None:
            raise PlanCallError(errors.TurnError("harness_error", "Claude stopped without answering. Try again.",
                                                 raw=" ".join(stderr)[-500:]))
        if result.is_error or limit_hit:
            raise PlanCallError(errors.from_turn(result.result, getattr(result, "api_error_status", None),
                                                 result.subtype, resets_at, limit_hit))
        reply.text = "".join(texts) or str(result.result or "")
        reply.thinking = "\n\n".join(thoughts)
        reply.usage = dict(result.usage or {})
        reply.session_id = str(result.session_id or resume or session_id or "")
        if keep or resume:
            remember_thread(reply.session_id, reply.store, "claude")
    except BaseException:
        await asyncio.shield(close())
        if fresh:
            end_thread({"kind": "claude", "session_id": session_id, "store": reply.store})
        raise
    reply.cleanup = close
    return reply


# ---------------------------------------------------------------------------
# Antigravity: one agy ACP session
# ---------------------------------------------------------------------------


async def _agy_call(config: Any, rendered: Rendered, *, resume: Optional[str] = None, keep: bool = False) -> Reply:
    began = time.monotonic()
    from ai_connections.antigravity import provider as agy

    from .drivers import acp
    from .drivers.base import Reasoning, SessionSpec, Text, TurnEnded, TurnInput

    located = await agy.locate()
    if located is None:
        raise PlanCallError(acp.not_installed())
    provider = _provider(config)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    # Stimma's own agy folder, the one chats use; never a per-session folder (its conversations are removed after).
    store = acp.chat_store()
    threaded = keep or bool(resume)
    # A thread's sessions all start in the same folder, so agy finds them again; a one-off gets its own.
    work = agy.workdir() if threaded else Path(tempfile.mkdtemp(prefix="stimma-agy-call-"))
    spec = SessionSpec(program=str(located.path), declared_env=declared, cwd=str(work), system_prompt=rendered.system,
                       mcp_url="", mcp_token="", tool_names=[], model=str(getattr(config, "model", "") or ""),
                       effort=getattr(config, "reasoning_level", None), persist=threaded, resume=resume)
    session = acp.AcpSession(spec, sign_in_guard=True, store=store)
    reply = Reply(model=spec.model or "", store=store.to_json() if threaded else "")

    async def close() -> None:
        try:
            await session.close()  # a one-off isn't kept: agy's conversation is removed from its store
            if not threaded and session.session_id and session.forgotten is False:
                log.warning("an Antigravity small call's conversation wasn't removed")
        finally:
            if not threaded:
                shutil.rmtree(work, ignore_errors=True)

    try:
        try:
            await session.start()
        except acp.NotReady as exc:
            raise PlanCallError(exc.error) from None
        except (asyncio.TimeoutError, acp.SessionLost, OSError) as exc:
            raise PlanCallError(acp.harness_error(f"{type(exc).__name__}: {exc}",
                                                  "The Antigravity CLI didn't start. Try again.")) from None
        if resume and not session.resumed:
            # agy opened a new session instead: the thread's conversation is gone. This one isn't used.
            new_id = session.session_id
            await session.close()
            if new_id:
                await acp.forget_session(spec.program, store, new_id, declared, spec.cwd)
            raise PlanCallError(acp.harness_error("session not resumed", "Antigravity lost the conversation."))
        reply.start_ms = _ms(began)
        reply.session_id = session.session_id or ""
        if threaded:
            remember_thread(reply.session_id, reply.store, "antigravity")
        asked = time.monotonic()
        await session.send(TurnInput(uid=uuid.uuid4().hex, text=rendered.text, images=rendered.images,
                                     opens_turn=True))
        texts: list[str] = []
        thoughts: list[str] = []
        ended = None
        try:
            async for event in session.events():
                if isinstance(event, Text):
                    texts.append(event.text)
                elif isinstance(event, Reasoning):
                    thoughts.append(event.text)
                elif isinstance(event, TurnEnded):
                    ended = event
                    break
        except acp.PromptRejected as exc:
            raise PlanCallError(exc.error) from None
        reply.model_ms = _ms(asked)
        if ended is None or ended.is_error:
            error = getattr(ended, "error", None) or acp.harness_error(
                (getattr(ended, "result", None) or "")[:500], "Antigravity stopped with an error. Try again.")
            if ended is not None and ended.subtype == "error_max_turns":
                error = acp.harness_error("max turns", "Antigravity stopped before answering. Try again.")
            raise PlanCallError(error)
        reply.text = "\n\n".join(t for t in texts if t)
        reply.thinking = "\n\n".join(thoughts)
        reply.usage = dict(ended.usage or {})
    except BaseException:
        await asyncio.shield(close())
        _forget_failed_first_turn("antigravity", reply, keep, resume)
        raise
    reply.cleanup = close
    return reply


def _forget_failed_first_turn(kind: str, reply: Reply, keep: bool, resume: Optional[str]) -> None:
    """A thread's first turn failed: its thread never holds the session, so it is removed now."""
    if keep and not resume and reply.session_id:
        end_thread({"kind": kind, "session_id": reply.session_id, "store": reply.store})


# ---------------------------------------------------------------------------
# Kept sessions: removed when their thread ends
# ---------------------------------------------------------------------------
#
# A thread's session stays in the plan's own store until the thread ends:
# Claude Code's config dir (Stimma's own when isolated, else the user's), or
# agy's store (always Stimma's own folder). Each one kept is listed in a small
# file, so one whose thread never ended (Stimma stopped, its pool was let go)
# is removed at the next start.
#
# Claude Code: removed with the Agent SDK's documented ``delete_session``. It
# finds sessions under the calling process's own CLAUDE_CONFIG_DIR (or
# ~/.claude). A session there (the desktop case) is removed in this process; one
# in another config dir (isolated, or set by the connection) by a short child
# Python given that dir, and not at all in a packaged build, which has no
# Python to run; its record stays, so it is tried again at each start (noted once
# per session). Stimma's own environment is never changed.

_threads_lock = threading.Lock()
_BOOT = uuid.uuid4().hex   # this process: its own threads are never swept
DELETE_CLAUDE_SESSION = """\
import sys
from claude_agent_sdk import delete_session
try:
    delete_session(sys.argv[1], directory=sys.argv[2])
except FileNotFoundError:
    pass
"""


def _threads_file() -> Path:
    import app_dirs

    return app_dirs.get_data_dir() / "plan-threads.json"


def _kept_threads() -> dict[str, dict]:
    """session id -> {"kind", "store", "boot" (the process that kept it), "deferred" (can't be removed here)}."""
    try:
        data = json.loads(_threads_file().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): {"kind": str(v.get("kind") or "antigravity"), "store": str(v.get("store") or ""),
                     "boot": str(v.get("boot") or ""), **({"deferred": True} if v.get("deferred") else {})}
            for k, v in data.items() if isinstance(v, dict)}


def _save_threads(kept: dict[str, dict]) -> None:
    path = _threads_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept))
        tmp.replace(path)
    except OSError:
        log.warning("couldn't record kept plan sessions", exc_info=True)


def remember_thread(session_id: str, store: str, kind: str) -> None:
    if not session_id:
        return
    entry = {"kind": kind, "store": store, "boot": _BOOT}
    with _threads_lock:
        kept = _kept_threads()
        if kept.get(session_id) != entry:
            kept[session_id] = entry
            _save_threads(kept)


def _defer(session_id: str) -> bool:
    """Mark a kept session as one this build can't remove. True the first time."""
    with _threads_lock:
        kept = _kept_threads()
        entry = kept.get(session_id)
        if entry is None or entry.get("deferred"):
            return False
        entry["deferred"] = True
        _save_threads(kept)
        return True


def _let_go(session_id: str) -> None:
    with _threads_lock:
        kept = _kept_threads()
        if kept.pop(session_id, None) is not None:
            _save_threads(kept)


async def _forget_thread(kind: str, session_id: str, store: str) -> bool:
    forget = {"claude": _forget_claude, "antigravity": _forget_agy}.get(kind)
    if forget is None or not session_id:
        _let_go(session_id)
        return True
    await settled(session_id)   # never while its last process is still writing it
    gone = await forget(session_id, store)
    if gone:
        _let_go(session_id)
    return gone


def _own_claude_config_dir() -> str:
    """The config dir the Agent SDK's session functions use in this process (never changed by Stimma)."""
    import os

    return os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")


def _same_dir(a: str, b: str) -> bool:
    import os

    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


async def _forget_claude(session_id: str, config_dir: str) -> bool:
    """Remove a kept Claude Code session from the config dir it was written to. True when it's gone
    (or never could be: no config dir, an id that isn't one)."""
    import sys

    from ai_connections.claude import provider as claude

    if not config_dir:
        return True
    workdir = str(claude.workdir())
    if _same_dir(config_dir, _own_claude_config_dir()):
        # The SDK finds it on its own (the desktop case: the user's ~/.claude).
        from claude_agent_sdk import delete_session

        try:
            await asyncio.to_thread(delete_session, session_id, workdir)
        except FileNotFoundError:
            pass
        except ValueError:
            log.warning("not removing a Claude Code session with an unexpected id")
        return True
    if getattr(sys, "frozen", False):
        # Another config dir (isolated, or set by the connection). In a packaged build there is no
        # Python to run the SDK in for it, and Stimma's own environment is never changed: left as is,
        # its record kept so it is tried again (and stays visible).
        if _defer(session_id):
            log.info("a kept Claude Code session in another config dir isn't removed in this build")
        return False
    from ai_connections import claude_launch

    env = claude_launch.environment({"CLAUDE_CONFIG_DIR": config_dir})
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", DELETE_CLAUDE_SESSION, session_id, workdir,
        env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), CLEANUP_SECONDS)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        return False
    if proc.returncode != 0:
        log.warning("couldn't remove a Claude Code session", detail=err.decode(errors="replace")[-300:])
        return False
    return True


async def _forget_agy(session_id: str, store_json: str) -> bool:
    """Remove a thread's conversation from agy's store (never one in use). True when it's gone."""
    from ai_connections.antigravity import provider as agy

    from .drivers import acp

    if not await _left_live(session_id):
        return False   # still in use: removed at the next start
    store = acp.Store.from_json(store_json)
    if store is None or not store.owned:
        return True
    located = await agy.locate()
    if located is None:
        return False
    provider = next((p for p in _providers() if p.kind == "antigravity" and not p.deleted_at), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    return await acp.forget_session(str(located.path), store, session_id, declared, str(agy.workdir()))


LIVE_WAIT_SECONDS = 30.0


async def _left_live(session_id: str) -> bool:
    """Wait (a while) for agy's session to be out of use; True once it is."""
    from .drivers import acp

    loop = asyncio.get_running_loop()
    until = loop.time() + LIVE_WAIT_SECONDS
    while session_id in acp._LIVE_SESSIONS:
        if loop.time() >= until:
            return False
        await asyncio.sleep(0.1)
    return True


def _providers() -> list:
    from config import get_settings

    return list(getattr(get_settings(), "llm_providers", []) or [])


def end_thread(state: dict) -> None:
    """A thread ended (``llm_threads.Thread.end``): its kept session is removed, in the background."""
    kind, session_id = str(state.get("kind") or ""), str(state.get("session_id") or "")
    if kind not in PLAN_KINDS or not session_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return   # no loop here: removed at the next start

    async def run() -> None:
        try:
            await asyncio.wait_for(_forget_thread(kind, session_id, str(state.get("store") or "")),
                                   CLEANUP_SECONDS + 5)
        except Exception as exc:  # noqa: BLE001 - removed at the next start
            log.warning("removing a thread's kept session failed", kind=kind, error=type(exc).__name__)

    task = loop.create_task(run())
    _cleanups.add(task)
    task.add_done_callback(_cleanups.discard)


async def sweep_threads() -> int:
    """After startup: remove the kept sessions of earlier runs' threads that never ended.

    Returns how many. Threads this process opened are left alone."""
    removed = 0
    for session_id, entry in _kept_threads().items():
        if entry["boot"] == _BOOT:
            continue
        try:
            removed += int(await asyncio.wait_for(_forget_thread(entry["kind"], session_id, entry["store"]),
                                                  CLEANUP_SECONDS + 5))
        except Exception as exc:  # noqa: BLE001 - tried again next start
            log.warning("removing a leftover kept session failed", kind=entry["kind"], error=type(exc).__name__)
    return removed
