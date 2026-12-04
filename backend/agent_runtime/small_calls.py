"""Model calls outside a chat turn ("small calls") on the Claude and Antigravity plans.

Chat titles, quick tasks, the tool screen's assistant, Fluent, Improve, flow
``llm()`` steps and the rest go through ``llm.llm_completion``. On a ChatGPT
plan, an API key, a local server or Stimma Cloud that is one HTTP request. A
Claude or Antigravity plan has no API Stimma may call: each small call is one
short session of the plan's own program, started the way chats start it.

Claude: one Agent SDK session through ``ai_connections.claude_launch`` (the
allowlisted environment plus the connection's declared variables and the
fixed chat-session ones), with Claude Code's own tools, settings, skills and
MCP servers off (``setting_sources=[]``, ``tools=[]``, strict MCP config and
no servers), ``--no-session-persistence``, one turn, the caller's system
prompt in place of Claude Code's, and the slot's model and effort.

Antigravity: one ACP session through the chat driver's ``AcpSession`` (same
launch, ask-first mode, every one of agy's own tools refused), with no MCP
servers and the slot's Gemini model; its conversation is removed from agy's
store when it ends.

What a caller sends becomes one prompt: system messages become the system
prompt, and a conversation (earlier turns, tool calls and their results) is
written out as a transcript ahead of the last message. Images in the messages
go along as images. A caller that offers tools (the tool screen's assistant)
gets them described in the system prompt; the model writes each call as a
``<tool_call>`` block, read back into ordinary tool calls (one more try when a
block can't be read). Structured output stays what it is for every model: the
caller's prompt asks for JSON and the caller parses the text.

Each plan runs at most ``CONCURRENCY`` small calls at once; the rest wait, so a
fan-out (Fluent, ``llm_complete_batch``) never starts a crowd of sessions. A
call that fails ends with ``PlanCallError``, an ``LLMUnavailableError`` carrying
the same typed error a chat turn shows (plan limit with its reset time, signed
out, not installed, model unavailable, busy).
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from core.logging import get_logger
from llm import FinishReason, LLMResponse, ToolCall, Usage
from llm_resolver import LLMUnavailableError

from . import errors

log = get_logger(__name__)

PLAN_KINDS = ("claude", "antigravity")
# Small calls each plan runs at once; the rest wait their turn.
CONCURRENCY = 2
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


def _tool_call_text(call: dict) -> str:
    function = call.get("function") or {}
    raw = function.get("arguments")
    try:
        arguments = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
    except ValueError:
        arguments = raw
    return "<tool_call>" + json.dumps({"name": function.get("name") or call.get("name"), "arguments": arguments},
                                      ensure_ascii=False) + "</tool_call>"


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


def render(messages: list[dict], tools: Optional[list[dict]] = None) -> Rendered:
    """One system prompt and one prompt from a caller's chat messages."""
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

    if len(turns) == 1 and turns[0].get("role") == "user":
        return Rendered(system=system, text=_text_and_images(turns[0].get("content"), images), images=images)

    names: dict[str, str] = {}
    blocks = []
    for message in turns:
        role = message.get("role")
        text = _text_and_images(message.get("content"), images).strip()
        if role == "assistant":
            calls = message.get("tool_calls") or []
            for call in calls:
                names[str(call.get("id") or "")] = str((call.get("function") or {}).get("name") or "")
            body = "\n".join(([text] if text else []) + [_tool_call_text(c) for c in calls])
            blocks.append(f"<assistant>\n{body}\n</assistant>")
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            name = message.get("name") or names.get(call_id, "")
            blocks.append(f'<tool_result name="{name}">\n{text}\n</tool_result>')
        else:
            blocks.append(f"<user>\n{text}\n</user>")
    prompt = ("The conversation so far:\n\n" + "\n\n".join(blocks)
              + "\n\nWrite the assistant's next reply. Reply with the reply only, without <assistant> tags.")
    return Rendered(system=system, text=prompt, images=images)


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

_slots: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}
_cleanups: set[asyncio.Task] = set()
_running: dict[str, int] = {}
peak: dict[str, int] = {}  # most small calls seen running at once, per plan (for tests and the probe)


def _slot(kind: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    entry = _slots.get(kind)
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Semaphore(CONCURRENCY))
        _slots[kind] = entry
    return entry[1]


@dataclass
class Reply:
    text: str = ""
    thinking: str = ""
    usage: dict = field(default_factory=dict)
    model: str = ""
    queued_ms: int = 0  # waiting for the plan's slot
    start_ms: int = 0  # finding and starting the program, up to ready for the prompt
    model_ms: int = 0  # the prompt sent, up to the answer
    # Ends the session (process, temporary files, agy's conversation). Run after the answer is
    # handed back, while the call still holds its slot.
    cleanup: Optional[Callable[[], Awaitable[None]]] = None


async def complete(config: Any, messages: list[dict], *, tools: Optional[list[dict]] = None,
                   thinking: Optional[dict] = None, **_ignored: Any) -> LLMResponse:
    """One small call on the plan ``config`` resolves to, as an ``LLMResponse``."""
    kind = str(getattr(config, "provider_kind", ""))
    rendered = render(messages, tools)
    offered = tool_names(tools)
    began = time.monotonic()
    reply = await _call(kind, config, rendered)
    content, calls, unreadable = read_reply(reply.text, offered)
    if unreadable:
        log.info("small call: a tool call couldn't be read; asking once more", kind=kind)
        again = Rendered(system=rendered.system, text=f"{rendered.text}\n\n{RETRY_NOTE}", images=rendered.images)
        retry = await _call(kind, config, again)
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


async def _call(kind: str, config: Any, rendered: Rendered) -> Reply:
    """One session, inside the plan's slot. The slot is held until the session is cleaned up."""
    run = {"claude": _claude_call, "antigravity": _agy_call}.get(kind)
    if run is None:
        raise PlanCallError(errors.TurnError("llm_plan_not_ready", "This plan can't answer here."))
    slot = _slot(kind)
    waited = time.monotonic()
    await slot.acquire()
    queued_ms = int((time.monotonic() - waited) * 1000)
    _running[kind] = _running.get(kind, 0) + 1
    peak[kind] = max(peak.get(kind, 0), _running[kind])
    reply: Optional[Reply] = None
    outcome = "error"
    try:
        reply = await asyncio.wait_for(run(config, rendered), CALL_SECONDS)
        outcome = "ok"
        reply.queued_ms = queued_ms
        return reply
    except asyncio.TimeoutError:
        outcome = "timeout"
        name = PLAN_NAMES.get(kind, kind)
        raise PlanCallError(errors.TurnError("llm_provider_unavailable",
                                             f"{name} took too long to answer. Try again.", raw="small call timeout"))
    except PlanCallError as exc:
        outcome = exc.code
        raise
    finally:
        log.info("plan small call", kind=kind, model=str(getattr(config, "model", "")), outcome=outcome,
                 queued_ms=queued_ms, start_ms=reply.start_ms if reply else None,
                 model_ms=reply.model_ms if reply else None)
        cleanup = reply.cleanup if reply is not None else None
        if cleanup is None:
            _release(kind, slot)
        else:
            task = asyncio.get_running_loop().create_task(_clean(kind, slot, cleanup))
            _cleanups.add(task)
            task.add_done_callback(_cleanups.discard)


async def _clean(kind: str, slot: asyncio.Semaphore, cleanup: Callable[[], Awaitable[None]]) -> None:
    began = time.monotonic()
    try:
        await asyncio.wait_for(cleanup(), CLEANUP_SECONDS)
    except Exception as exc:  # noqa: BLE001 - logged; the slot is released either way
        log.warning("small call cleanup failed", kind=kind, error=type(exc).__name__)
    finally:
        log.debug("plan small call cleaned up", kind=kind, cleanup_ms=int((time.monotonic() - began) * 1000))
        _release(kind, slot)


def _release(kind: str, slot: asyncio.Semaphore) -> None:
    _running[kind] = max(0, _running.get(kind, 0) - 1)
    slot.release()


async def drain() -> None:
    """Wait for every small call's cleanup (tests, shutdown)."""
    while _cleanups:
        await asyncio.gather(*list(_cleanups), return_exceptions=True)


def _provider(config: Any):
    """The plan connection the config came from (its declared variables)."""
    from config import get_settings

    route = str(getattr(config, "model_route_id", "") or "")
    provider_id = route.split(":", 1)[0] if ":" in route else ""
    kind = getattr(config, "provider_kind", None)
    providers = list(getattr(get_settings(), "llm_providers", []) or [])
    return (next((p for p in providers if p.id == provider_id), None)
            or next((p for p in providers if p.kind == kind and not p.deleted_at), None))


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


# ---------------------------------------------------------------------------
# Claude: one Claude Code session
# ---------------------------------------------------------------------------


def claude_options(program: str, cwd: str, system: str, model: str, effort: Optional[str], stderr=None):
    """The session options of a small call on Claude (see the module docstring)."""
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
        extra_args={"no-session-persistence": None, "name": "Stimma"},
        max_turns=1,
    )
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


async def _claude_call(config: Any, rendered: Rendered) -> Reply:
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

    def keep(line: str) -> None:
        stderr.append(line)
        del stderr[:-20]

    options = claude_options(str(located.path), str(claude.workdir()), rendered.system,
                             str(getattr(config, "model", "") or ""), getattr(config, "reasoning_level", None), keep)
    reply = Reply(model=str(getattr(config, "model", "") or ""))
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
    except BaseException:
        await asyncio.shield(close())
        raise
    reply.cleanup = close
    return reply


# ---------------------------------------------------------------------------
# Antigravity: one agy ACP session
# ---------------------------------------------------------------------------


async def _agy_call(config: Any, rendered: Rendered) -> Reply:
    began = time.monotonic()
    from ai_connections.antigravity import provider as agy

    from .drivers import acp
    from .drivers.base import Reasoning, SessionSpec, Text, TurnEnded, TurnInput

    located = await agy.locate()
    if located is None:
        raise PlanCallError(acp.not_installed())
    provider = _provider(config)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    # agy's own store (or Stimma's agy folder), never a per-session folder: agy finds no sign-in there.
    store = acp.chat_store(declared, provider, persist=True)
    work = Path(tempfile.mkdtemp(prefix="stimma-agy-call-"))
    spec = SessionSpec(program=str(located.path), declared_env=declared, cwd=str(work), system_prompt=rendered.system,
                       mcp_url="", mcp_token="", tool_names=[], model=str(getattr(config, "model", "") or ""),
                       effort=getattr(config, "reasoning_level", None), persist=False)
    session = acp.AcpSession(spec, sign_in_guard=True, store=store)
    reply = Reply(model=spec.model or "")

    async def close() -> None:
        try:
            await session.close()  # not persisted: agy's conversation is removed from its store
            if session.session_id and session.forgotten is False:
                log.warning("an Antigravity small call's conversation wasn't removed")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    try:
        try:
            await session.start()
        except acp.NotReady as exc:
            raise PlanCallError(exc.error) from None
        except (asyncio.TimeoutError, acp.SessionLost, OSError) as exc:
            raise PlanCallError(acp.harness_error(f"{type(exc).__name__}: {exc}",
                                                  "The Antigravity CLI didn't start. Try again.")) from None
        reply.start_ms = _ms(began)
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
        raise
    reply.cleanup = close
    return reply
