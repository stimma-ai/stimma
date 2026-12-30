"""Models Stimma drives itself, through Pydantic AI, in process.

ChatGPT plan, API keys (OpenAI, Anthropic, OpenRouter, Together, Fireworks,
any OpenAI-compatible service), local servers and Stimma Cloud chat models.
Pydantic AI runs the agent loop: model request, the reply's tool calls, their
results back, until the model answers without a call (or calls ``finish``).
Calls run one at a time in the model's order, as Stimma's own loop ran them;
only tools that just read (the ones the MCP endpoint marks read-only) run
side by side.

- The model is :class:`StimmaModel`: every request goes through Stimma's own
  transport (``llm.llm_completion``), so each provider keeps exactly what it
  had: its endpoint and client identity (the ChatGPT plan's app sign-in token
  and route, Stimma Cloud's access headers and token refresh), reasoning
  dialects, prompt caching, retries, typed errors and usage.
- Tools are the chat agent's registry, the same schemas the MCP endpoint
  serves, and every call goes through ``dispatch.call`` in process: one
  admission, one ledger, one receipt per call.
- History is the chat's own record: each request is the conversation as it
  stood when this turn started (every item of the turns before it, whatever
  order they finished in), rebuilt from chat items as Stimma's own loop always
  did, with its compression and context budget, followed by this turn's
  messages. So a history edit, a retry or a switch of model needs no session
  repair; the next request simply reflects it. A long run sheds its oldest
  tool output first and drops whole steps only as a last resort.
- A steer joins the next step: it is appended to the request that carries the
  step's tool results, and counts as taken in only once that request goes out.
  One that arrives while the model writes its final answer opens one more step.
- A skill loaded by a call reaches the model in the very next request.
- A pause (``ask_user``, a permission card) or a Stop ends the turn at the next
  step boundary; nothing more is asked of the model.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, AsyncIterator, Optional

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from pydantic_ai import Agent, RunContext, UsageLimits  # noqa: E402
from pydantic_ai.exceptions import UsageLimitExceeded  # noqa: E402
from pydantic_ai.messages import (  # noqa: E402
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters  # noqa: E402
from pydantic_ai.tools import Tool  # noqa: E402
from pydantic_ai.usage import RequestUsage  # noqa: E402
from pydantic_graph import End  # noqa: E402

from core.logging import get_logger  # noqa: E402

from .. import errors  # noqa: E402
from .base import (  # noqa: E402
    Accepted,
    Capabilities,
    Compacted,
    RateLimit,
    Reasoning,
    Started,
    Text,
    ToolResultCommitted,
    ToolUse,
    TurnEnded,
    TurnInput,
)
from . import repair  # noqa: E402

log = get_logger(__name__)

CAPABILITIES = Capabilities(
    steer="step_boundary", cancel_reaches_tools=True, parallel_tools="read_only", truncate_tail=True,
    compaction_events=False, image_input=True, usage="tokens", tools_via="in_process",
)
DRIVER = "pydantic_ai"
# A backstop for a run nobody is watching; Stop, quotas and the repeated-call
# check end real runs long before it.
MAX_STEPS = 1000
# Pictures kept in view at once. Work with a handful of clips needs more than a handful: under
# that, a model that looks at each in turn loses the first by the last and starts over. A server
# that allows fewer says so, and gets fewer (IMAGE_CAPS).
MAX_TAIL_IMAGES = 12
STEER_REMINDER = (
    "<system-reminder>\n"
    "The user sent the message above while you were working. Take it into account "
    "and carry on with the task; don't redo finished work unless they ask.\n"
    "</system-reminder>"
)
# A model repeating a call whose result it already has is stuck or about to be;
# it may be deliberate (a retry, another take), so warn first, then pause.
REPEAT_NUDGE_AT = 5
REPEAT_STOP_AT = 15
REPEAT_NUDGE = (
    "<system-reminder>\n"
    "You've made the same tool call with the same arguments {n} times in a row. If you expect a new result each "
    "time, carry on. Otherwise try a different approach, or tell the user what's blocking you.\n"
    "</system-reminder>"
)
REPEAT_STOP_TEXT = ("I've repeated the same step {n} times in a row, so I've paused here in case I'm stuck. "
                    "Tell me to keep going, or point me in a different direction, and I'll pick up from where "
                    "I left off.")
# A run can also circle through different calls without showing anything.
# A single slow generation never qualifies. This reminder never stops work.
QUIET_STEPS = 20
QUIET_SECONDS = 120
_FINISH = {"stop": "stop", "length": "length", "tool_calls": "tool_call", "content_filter": "content_filter",
           "error": "error"}
# Context windows a provider reported enforcing (a local server started with a smaller
# --max-model-len than its Stimma setting says), by (endpoint, model), for this process's
# lifetime: one rejected request, then every request fits.
CONTEXT_CAPS: dict[tuple[str, str], int] = {}
_CONTEXT_LIMIT_PATTERNS = (
    re.compile(r"maximum context length is\s*([\d,]+)\s*tokens", re.IGNORECASE),
    re.compile(r"max(?:imum)?[_ -]?model[_ -]?len(?:gth)?[^\d]{0,20}([\d,]+)", re.IGNORECASE),
)
# Images per request a provider reported allowing (vLLM's --limit-mm-per-prompt), by
# (endpoint, model), learned the same way.
IMAGE_CAPS: dict[tuple[str, str], int] = {}
_IMAGE_LIMIT_PATTERN = re.compile(r"at most\s+(\d+)\s+image\(s\)\s+may be provided in one prompt", re.IGNORECASE)
_OVERFLOW_HINTS = ("context length", "context_length", "maximum context", "context window", "prompt is too long",
                   "too many tokens", "maximum number of tokens", "reduce the length", "input is too long")


def _db(profile_id: str):
    from database_registry import get_database_registry
    return get_database_registry().get_database(profile_id)


def _context_key(config) -> tuple[str, str]:
    return str(config.get_api_base() or "").rstrip("/"), str(config.get_model() or "")


def reported_context_limit(exc: BaseException) -> Optional[int]:
    """The context window a provider says it enforces, from its rejection of a request (None if it didn't say)."""
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) not in {400, 413, 422}:
        return None
    try:
        body = response.text or ""
    except Exception:  # noqa: BLE001
        return None
    for pattern in _CONTEXT_LIMIT_PATTERNS:
        match = pattern.search(body)
        if not match:
            continue
        try:
            limit = int(match.group(1).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if limit >= 1024:
            return limit
    return None


# -- typed errors ---------------------------------------------------------------


def turn_error(exc: BaseException) -> errors.TurnError:
    """What a failed model request tells the user, typed the way Stimma's own loop typed it."""
    from llm_http import ContentFilteredError, QuotaExceededError, classify_provider_http_error
    from llm_resolver import LLMUnavailableError

    from agent.v2.service import _format_raw_error

    # The provider's own message (sanitized) goes behind the error's Details, as in Stimma's own loop.
    raw = _format_raw_error(exc)[:2000]
    if isinstance(exc, QuotaExceededError):
        return errors.TurnError("quota_exceeded", str(exc), raw=raw,
                                extra={"session": getattr(exc, "session", None), "weekly": getattr(exc, "weekly", None)})
    if isinstance(exc, ContentFilteredError):
        return errors.TurnError("content_filtered", str(exc), raw=raw)
    if isinstance(exc, LLMUnavailableError):
        return errors.TurnError(exc.code, str(exc), raw=raw)
    if _is_context_overflow(exc):
        return errors.TurnError("context_overflow", "This conversation no longer fits this model's context window. "
                                "Start a new chat, or choose a model with a larger window.", raw=raw)
    typed = classify_provider_http_error(exc) if isinstance(exc, Exception) else None
    if typed is None and _unreachable(exc):
        typed = "provider_connection_failed", "Could not reach this service."
    if typed:
        error_type, message = typed
        resets_at = _chatgpt_limit_reset() if error_type == "chatgpt_rate_limited" else None
        return errors.TurnError(error_type, message, raw=raw, resets_at=resets_at)
    return errors.TurnError("llm_error", str(exc) or type(exc).__name__, raw=raw)


def _unreachable(exc: BaseException) -> bool:
    """A provider SDK's own transport failure (the connection refused, dropped or timed out), not Stimma Cloud's."""
    import httpx

    seen = 0
    while exc is not None and seen < 5:
        if isinstance(exc, httpx.TransportError) or type(exc).__name__ in ("APIConnectionError", "APITimeoutError"):
            try:
                from privacy_lockdown import is_stimma_service_url
                request = getattr(exc, "request", None)
                if request is not None and is_stimma_service_url(str(request.url)):
                    return False
            except Exception:  # noqa: BLE001 - an unknown address is a provider's
                pass
            return True
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return False


def _is_context_overflow(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status not in (400, 413, 422):
        return False
    try:
        text = (response.text or "").lower()
    except Exception:  # noqa: BLE001
        text = str(exc).lower()
    return any(hint in text for hint in _OVERFLOW_HINTS)


def _chatgpt_limit_reset() -> Optional[str]:
    try:
        import chatgpt_auth
        limit = chatgpt_auth.current_limit(chatgpt_auth.load_account())
        return (limit or {}).get("resets_at")
    except Exception:  # noqa: BLE001 - the error stands without its reset time
        return None


# -- messages: Pydantic AI <-> Stimma's transport ---------------------------------------


def _image_part(content: BinaryContent) -> dict:
    data = base64.b64encode(content.data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{content.media_type};base64,{data}"}}


def _user_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    parts = []
    for piece in content or []:
        if isinstance(piece, str):
            parts.append({"type": "text", "text": piece})
        elif isinstance(piece, BinaryContent) and piece.is_image:
            parts.append(_image_part(piece))
    if all(p["type"] == "text" for p in parts):
        return "\n\n".join(p["text"] for p in parts)
    return parts


def _tool_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for piece in content:
            if isinstance(piece, BinaryContent) and piece.is_image:
                parts.append(_image_part(piece))
            elif isinstance(piece, str):
                parts.append({"type": "text", "text": piece})
            else:
                parts.append({"type": "text", "text": json.dumps(piece, default=str)})
        if all(p["type"] == "text" for p in parts):
            return "\n".join(p["text"] for p in parts)
        return parts
    return json.dumps(content, default=str)


def _assistant_message(response: ModelResponse) -> Optional[dict]:
    from agent.v2.conversation import replayable_provider_state, replayable_tool_calls

    text = "".join(p.content for p in response.parts if isinstance(p, TextPart))
    calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
    if not calls and not text.strip():
        return None  # an empty reply is never replayed (a retry is a clean re-sample)
    message: dict = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = replayable_tool_calls([{
            "id": call.tool_call_id, "type": "function",
            "function": {"name": call.tool_name, "arguments": call.args_as_json_str()},
        } for call in calls])
    state = (response.provider_details or {}).get("provider_state")
    if isinstance(state, dict) and calls:
        if state.get("kind") == "anthropic_message":
            message["_stimma_provider_state"] = state
        elif state.get("kind") == "openai_chat_tool_batch":
            state = replayable_provider_state(state)
            message["tool_calls"] = state["tool_calls"]
            message["_stimma_provider_state"] = state
    return message


def to_wire(messages: list[ModelMessage], context: frozenset[str] | set[str] = frozenset()) -> list[dict]:
    """This turn's messages in the shape Stimma's transport takes (OpenAI chat messages).

    ``context``: texts Stimma added (a loaded skill), sent user-shaped but
    marked as context, the way replayed history marks them.
    """
    out: list[dict] = []
    for message in messages:
        if isinstance(message, ModelResponse):
            converted = _assistant_message(message)
            if converted is not None:
                out.append(converted)
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                if isinstance(part.content, str) and part.content in context:
                    out.append({"role": "user", "name": "_stimma_context", "content": part.content})
                    continue
                out.append({"role": "user", "content": _user_content(part.content)})
            elif isinstance(part, ToolReturnPart):
                out.append({"role": "tool", "tool_call_id": part.tool_call_id, "content": _tool_content(part.content)})
            elif isinstance(part, RetryPromptPart):
                text = part.model_response()
                if part.tool_name and part.tool_call_id:
                    out.append({"role": "tool", "tool_call_id": part.tool_call_id, "content": text})
                else:
                    out.append({"role": "user", "content": text})
    _limit_images(out)
    return out


def reported_image_limit(exc: BaseException) -> Optional[int]:
    """The images-per-request limit a rejected request names, when it names one."""
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) != 400:
        return None
    try:
        match = _IMAGE_LIMIT_PATTERN.search(response.text or "")
    except Exception:  # noqa: BLE001
        return None
    return int(match.group(1)) if match else None


def _out_of_view(limit: int) -> str:
    """What stands in for a picture dropped from the request: that viewing them all again won't help."""
    kept = "your newest picture stays" if limit == 1 else f"your newest {limit} pictures stay"
    return (f"(You looked at this picture already; it is out of view now. Only {kept} in view, so go by what you "
            "saw. To compare more than that at once, put them together in one picture.)")


def _limit_images(messages: list[dict], limit: int = MAX_TAIL_IMAGES) -> None:
    """Only the newest few images stay in the request; older ones can be viewed again.

    Applies to the whole outgoing request (history and this turn together):
    servers such as vLLM reject a prompt with more images than they allow.
    Messages whose images are dropped get a new content list, so a cached
    history prefix that shares the old list is left intact.
    """
    seen = 0
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        replaced = None
        for index in range(len(content) - 1, -1, -1):
            if not isinstance(content[index], dict) or content[index].get("type") != "image_url":
                continue
            seen += 1
            if seen > limit:
                if replaced is None:
                    replaced = list(content)
                replaced[index] = {"type": "text", "text": _out_of_view(limit)}
        if replaced is not None:
            message["content"] = replaced


def _usage_of(resp) -> RequestUsage:
    usage = resp.usage
    cache_read = int(usage.cache_read_input_tokens or 0)
    cache_write = int(usage.cache_creation_input_tokens or 0)
    prompt = int(usage.prompt_tokens or 0)
    if not usage.cached_tokens_in_prompt:
        prompt += cache_read + cache_write
    return RequestUsage(input_tokens=prompt, output_tokens=int(usage.completion_tokens or 0),
                        cache_read_tokens=cache_read, cache_write_tokens=cache_write,
                        details={"reasoning_tokens": int(usage.reasoning_tokens or 0)})


def thinking_retry_budget(resp, sent: int, ceiling: int) -> Optional[int]:
    """A larger max_tokens for a reply that ran out while still thinking, or None.

    Only a reply with thinking and nothing else qualifies: one with text or
    tool calls already said something, and asking again would repeat it.
    """
    finish = getattr(resp.finish_reason, "value", str(resp.finish_reason))
    if resp.content or resp.tool_calls or not resp.thinking or finish != "length":
        return None
    retry = min(ceiling, max(2048, sent * 4))
    return retry if retry > sent else None


def to_response(resp, model_name: str) -> ModelResponse:
    parts: list = []
    if resp.thinking:
        parts.append(ThinkingPart(content=resp.thinking))
    if resp.content:
        parts.append(TextPart(content=resp.content))
    for call in resp.tool_calls:
        parts.append(ToolCallPart(tool_name=call.name, args=call.arguments, tool_call_id=call.id))
    quota = None
    if resp.quota is not None:
        quota = {"session_percent": resp.quota.session_percent, "weekly_percent": resp.quota.weekly_percent}
    details = {
        "provider_state": resp.provider_state,
        "context_tokens": int(resp.usage.context_tokens or 0),
        "elapsed_seconds": float(resp.elapsed_seconds or 0.0),
        "quota": quota,
        "finish_reason": resp.finish_reason.value,
    }
    return ModelResponse(parts=parts, usage=_usage_of(resp), model_name=resp.model or model_name,
                         provider_name="stimma", finish_reason=_FINISH.get(resp.finish_reason.value),
                         provider_details=details)


# -- the model ---------------------------------------------------------------------------------


class StimmaModel(Model):
    """One chat's model: Stimma's transport, with the chat's history before this turn as the prefix."""

    def __init__(self, session: "PydanticSession") -> None:
        super().__init__()
        self._session = session

    @property
    def model_name(self) -> str:
        return self._session.route.model_slug

    @property
    def system(self) -> str:
        return "stimma"

    async def request(self, messages: list[ModelMessage], model_settings,
                      model_request_parameters: ModelRequestParameters) -> ModelResponse:
        return await self._session.complete(messages)


# -- the session ---------------------------------------------------------------------------------


@dataclass
class _TurnTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    context: int = 0
    context_window: int = 0
    seconds: float = 0.0
    model: str = ""
    steps: int = 0
    tool_calls: int = 0
    taken_in: list[str] = field(default_factory=list)
    last_batch: Optional[list] = None
    repeats: int = 0
    note: Optional[str] = None  # a reminder for the next step
    stuck: bool = False
    last_text: str = ""
    checkpoint_step: int = 0
    checkpoint_time: float = field(default_factory=time.monotonic)

    def batch(self, calls: list[ToolCallPart]) -> None:
        signature = [(c.tool_name, json.dumps(c.args_as_dict(), sort_keys=True, default=str)) for c in calls]
        self.tool_calls += len(calls)
        if signature == self.last_batch:
            self.repeats += 1
        else:
            self.last_batch, self.repeats = signature, 1

    def steered(self) -> None:
        self.last_batch, self.repeats = None, 0
        self.checkpoint()

    def checkpoint(self) -> None:
        self.checkpoint_step = self.steps
        self.checkpoint_time = time.monotonic()

    def progress_reminder(self) -> Optional[str]:
        steps = self.steps - self.checkpoint_step
        seconds = time.monotonic() - self.checkpoint_time
        if steps < QUIET_STEPS or seconds < QUIET_SECONDS:
            return None
        self.checkpoint()
        return (
            f"<system-reminder>You've spent {int(seconds // 60)} minutes and {steps} steps without "
            "a visible update. If a first version is ready, show it now and refine it as a revision. "
            "Otherwise tell the user briefly what remains. Reuse saved work (stimma.state, "
            "await stimma.recall() for prior Python output) and cancel background tasks you no longer "
            "need with await stimma.tasks.cancel(id).</system-reminder>"
        )

    def add(self, response: ModelResponse) -> None:
        usage = response.usage
        details = response.provider_details or {}
        self.input_tokens += max(0, usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens)
        self.cache_read += usage.cache_read_tokens
        self.cache_write += usage.cache_write_tokens
        self.output_tokens += usage.output_tokens
        self.reasoning += int((usage.details or {}).get("reasoning_tokens", 0))
        self.context = int(details.get("context_tokens") or usage.input_tokens or self.context)
        self.context_window = int(details.get("context_window") or self.context_window)
        self.seconds += float(details.get("elapsed_seconds") or 0.0)
        self.model = response.model_name or self.model

    def usage(self) -> dict:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_read_input_tokens": self.cache_read, "cache_creation_input_tokens": self.cache_write,
                "reasoning_tokens": self.reasoning, "context_tokens": self.context,
                "context_window": self.context_window}


class _Halted(Exception):
    """A pause or Stop fenced the chat before the next request went out."""


def _renamed_state(state: dict, renamed: list[tuple[str, str]]) -> dict:
    """The provider's copy of a reply with its call ids renamed, call by call, in order."""
    fresh: dict[str, list[str]] = {}
    for old, new in renamed:
        fresh.setdefault(old, []).append(new)

    def rename(old: Any) -> Any:
        queue = fresh.get(old)
        return queue.pop(0) if queue else old

    kind = state.get("kind")
    if kind == "openai_chat_tool_batch" and isinstance(state.get("tool_calls"), list):
        return {**state, "tool_calls": [{**c, "id": rename(c.get("id"))} if isinstance(c, dict) else c
                                         for c in state["tool_calls"]]}
    if kind == "anthropic_message" and isinstance(state.get("content"), list):
        return {**state, "content": [{**b, "id": rename(b.get("id"))}
                                     if isinstance(b, dict) and b.get("type") == "tool_use" else b
                                     for b in state["content"]]}
    return state


def _batch_state(calls: list[ToolCallPart]) -> dict:
    """A reply's calls as one batch, so their results replay together whatever order they finished in."""
    return {"kind": "openai_chat_tool_batch", "tool_calls": [
        {"id": c.tool_call_id, "type": "function", "function": {"name": c.tool_name, "arguments": c.args_as_json_str()}}
        for c in calls]}


class PydanticSession:
    """One chat's in-process session; the actor talks to it as it talks to a harness."""

    capabilities = CAPABILITIES
    spec = None

    def __init__(self, *, profile_id: str, chat_id: int, grant, route, tool_scope: str) -> None:
        self.profile_id = profile_id
        self.chat_id = chat_id
        self.grant = grant
        self.route = route
        self.tool_scope = tool_scope
        self.session_id = f"stimma-{uuid.uuid4().hex}"
        self.client = self  # the actor checks a live session by this attribute
        self.tools_enabled = True
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._turn_open = False
        self._steers: list[TurnInput] = []
        self._steer_uids: set[str] = set()
        self._unsent: list[TurnInput] = []  # steers in a request that hasn't gone out yet
        self._halt = False
        self._system_prompt = ""
        self._agent_context = "main"
        self._prefix: Optional[list[dict]] = None
        self._dropped_noted = False
        # What this turn's history is: chat items up to _upto, without the ones
        # still waiting to go out as input (this turn's own, and later ones).
        self._upto: Optional[int] = None
        self._exclude: set[int] = set()
        self._correction = 1.0
        self._states: dict[str, Any] = {}
        self._seen_ids: set[str] = set()
        self._schemas: Optional[list[dict]] = None
        self._read_only: set[str] = set()
        self._agent: Optional[Agent] = None
        self._closed = False
        self._unfinished = False  # a tool in the last step reported work still to do
        self._totals: Optional[_TurnTotals] = None
        self._injections: list[str] = []  # skills loaded this step, for the next request
        self._context_texts: set[str] = set()
        self._finished = False  # the model called finish
        self._shown = False  # the turn showed the user media
        # A long run's oldest tool output, replaced to fit the window: call id -> replacement.
        self._squeezed: dict[str, str] = {}
        self._squeezed_code: dict[str, str] = {}
        self._python_runs: dict[str, int] = {}
        self.last_config = None  # the endpoint the last request resolved to (telemetry)
        self._turn_config = None  # pinned LLM config for the duration of a single turn (S5)
        self.thinking = True  # a scoped chat's kind may turn it off (the tool screen: off, as it always ran)
        self.scoped = False  # a scoped chat's session (no chat telemetry)
        self.ephemeral = bool(getattr(grant, "ephemeral", False))  # read-only snapshot fork: never mutates DB items
        self.max_steps = MAX_STEPS
        self._floor = 0  # chat items at or before this id are left out (a scoped chat's fresh start)
        self._snapshot_upto: Optional[int] = None
        self._snapshot_exclude: Optional[set[int]] = None
        self._include_history = True
        self._max_tokens: Optional[int] = None
        self._temperature: Optional[float] = None

    # -- what the actor calls --------------------------------------------------

    def begin_turn(self, *, system_prompt: str, agent_context: str, floor: int = 0,
                   upto: Optional[int] = None, exclude: Optional[set[int]] = None,
                   include_history: bool = True, max_tokens: Optional[int] = None,
                   temperature: Optional[float] = None) -> None:
        self._system_prompt = system_prompt
        self._agent_context = agent_context
        self._floor = floor
        self._turn_config = None
        self._prefix = None
        self._upto = None
        self._exclude = set()
        self._snapshot_upto = upto
        self._snapshot_exclude = set(exclude) if exclude is not None else None
        self._include_history = include_history
        self._max_tokens = max_tokens if (isinstance(max_tokens, int) and max_tokens > 0) else None
        self._temperature = float(temperature) if isinstance(temperature, (int, float)) else None
        self._states.clear()
        self._squeezed.clear()
        self._squeezed_code.clear()
        self._python_runs.clear()
        self._context_texts.clear()

    async def turn_check(self) -> None:
        return None

    async def send(self, item: TurnInput) -> None:
        if item.opens_turn:
            if self._task is not None and not self._task.done():
                raise RuntimeError("a turn is already running")
            await self._mark_history()
            self._turn_open = True
            self._halt = False
            self._steers.clear()
            self._steer_uids.clear()
            self._unsent.clear()
            self._task = asyncio.create_task(self._run_turn(item), name=f"pydantic-turn-{self.chat_id}")
            return
        if not self._turn_open or item.uid in self._steer_uids:
            return  # no turn to join: the actor sends it again as the next turn
        self._steer_uids.add(item.uid)
        self._steers.append(item)

    async def events(self) -> AsyncIterator:
        while True:
            yield await self._queue.get()

    async def interrupt(self) -> None:
        task = self._task
        if task is None or task.done():
            return
        self._halt = True
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), 10)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001 - the turn reports its own failure
            pass

    async def close(self) -> None:
        self._closed = True
        await self.interrupt()

    def stderr_tail(self) -> str:
        return ""

    # -- one turn ----------------------------------------------------------------

    def _emit(self, event) -> None:
        self._queue.put_nowait(event)

    def _take_steers(self) -> list[TurnInput]:
        steers, self._steers = self._steers, []
        return steers

    def _steer_parts(self, steers: list[TurnInput]) -> list[UserPromptPart]:
        """The steers as parts of the next request; they count as taken in once it goes out."""
        self._unsent.extend(steers)
        return [UserPromptPart(content=f"{steer.text}\n\n{STEER_REMINDER}") for steer in steers]

    def _reasoning(self, config) -> bool:
        """Whether this turn asks the model to reason at some effort above off."""
        level = getattr(config, "reasoning_level", None) or getattr(config, "reasoning_default", None)
        return bool(self.thinking) and level not in (None, "off")

    def _going_out(self) -> None:
        """A request is about to go out. Nothing goes out once the chat is fenced (a pause or Stop);
        the steers it carries are taken in only now, with no wait in between."""
        from .. import admission

        if self._halt or (not self.ephemeral and admission.gate(self.grant.chat_key).fenced):
            raise _Halted()
        for steer in self._unsent:
            self._emit(Accepted(uid=steer.uid))
            if self._totals is not None:
                self._totals.taken_in.append(steer.uid)
        self._unsent.clear()

    def _visible(self) -> bool:
        totals = self._totals
        return self._shown or bool(totals is not None and totals.last_text.strip())

    def _finish_requested(self) -> None:
        self._finished = True

    async def _run_turn(self, item: TurnInput) -> None:
        from llm_correlation import llm_correlation_context

        started = time.monotonic()
        totals = self._totals = _TurnTotals()
        history: list[ModelMessage] = []
        subtype, is_error, error, result = "success", False, None, None
        self._emit(Started(session_id=self.session_id, version="", tools=self._tool_names(), servers=[]))
        self._emit(Accepted(uid=item.uid))
        totals.taken_in.append(item.uid)
        prompt: Any = item.text if not item.images else [item.text, *[
            BinaryContent(data=base64.b64decode(i["data"]), media_type=i.get("media_type", "image/jpeg"))
            for i in item.images]]
        nudged = False
        failure: Optional[BaseException] = None
        self._unfinished = False
        self._finished = False
        self._shown = False
        self._injections.clear()
        try:
            with llm_correlation_context(self._agent_context, chat_id=self.chat_id):
                while True:
                    last = await self._one_run(prompt, history, totals)
                    if self._halt or totals.stuck:
                        break
                    steers = self._take_steers()
                    if steers:
                        # Arrived while the model wrote its answer: one more step takes it in.
                        totals.steered()
                        self._finished = False
                        prompt = [p.content for p in self._steer_parts(steers)]
                        continue
                    if self._finished or self.max_steps <= 1:
                        break
                    nudge = repair.nudge_for(last, unfinished=self._unfinished)
                    if nudge and not nudged:
                        nudged = True
                        self._unfinished = False
                        prompt = nudge
                        continue
                    if nudge:
                        self._emit(Text(text=repair.INCOMPLETE_TEXT, message_id=None, anchor=None))
                    break
        except asyncio.CancelledError:
            subtype = "interrupted"
        except _Halted:
            pass  # fenced before the next request: the turn ends at this step boundary
        except UsageLimitExceeded as exc:
            subtype, is_error, result = "error_max_turns", True, str(exc)
        except Exception as exc:  # noqa: BLE001 - every failure ends the turn as a typed error
            log.warning("model request failed", chat=self.chat_id, error=type(exc).__name__)
            subtype, is_error, error, result = "error", True, turn_error(exc), str(exc)[:500]
            failure = exc
        finally:
            _track_turn(self, subtype, totals, started, failure)
            self._turn_open = False
            self._turn_config = None
            for steer in [*self._unsent, *self._take_steers()]:
                self._steer_uids.discard(steer.uid)  # never sent: the actor sends it again
            self._unsent.clear()
            model_usage = {totals.model: {}} if totals.model else None
            self._emit(TurnEnded(
                session_id=self.session_id, subtype=subtype, is_error=is_error, result=result,
                taken_in=list(totals.taken_in), usage=totals.usage(), model_usage=model_usage,
                api_error_status=None, terminal_reason=None,
                duration_ms=int((time.monotonic() - started) * 1000), error=error,
            ))

    async def _one_run(self, prompt: Any, history: list[ModelMessage], totals: _TurnTotals) -> Optional[ModelResponse]:
        from pydantic_ai._agent_graph import CallToolsNode, ModelRequestNode

        agent = self._agent_for_session()
        limits = UsageLimits(request_limit=max(1, self.max_steps - totals.steps), tool_calls_limit=None)
        last: Optional[ModelResponse] = None
        unsent: Optional[ModelRequest] = None
        async with agent.iter(prompt, message_history=list(history), usage_limits=limits) as run:
            node = run.next_node
            while not isinstance(node, End):
                if isinstance(node, ModelRequestNode):
                    if self._halt or totals.stuck or self._finished:
                        unsent = node.request  # its tool results stay in the history
                        break
                    if self._injections:
                        # A skill loaded in the last step: its instructions go in with the results.
                        for text in self._injections:
                            self._context_texts.add(text)
                            node.request.parts.append(UserPromptPart(content=text))
                        self._injections.clear()
                    steers = self._take_steers()
                    if steers:
                        totals.steered()
                        node.request.parts.extend(self._steer_parts(steers))
                    if not totals.note and not self.scoped and not self.ephemeral:
                        totals.note = totals.progress_reminder()
                    if totals.note:
                        self._context_texts.add(totals.note)
                        node.request.parts.append(UserPromptPart(content=totals.note))
                        totals.note = None
                elif isinstance(node, CallToolsNode):
                    last = node.model_response
                    totals.steps += 1
                    totals.add(last)
                    self._project(last)
                    text = repair.text_of(last)
                    if text.strip():
                        totals.last_text = text
                        totals.checkpoint()
                    calls = repair.calls_of(last)
                    self._keep_state(last, calls)
                    if calls:
                        self._unfinished = False  # a new batch supersedes the last one's report
                        totals.batch(calls)
                        if totals.repeats >= REPEAT_STOP_AT and not self._steers:
                            log.warning("same tool calls repeated, pausing", chat=self.chat_id, times=totals.repeats)
                            totals.stuck = True  # this batch still runs; nothing is asked after it
                        elif totals.repeats == REPEAT_NUDGE_AT:
                            totals.note = REPEAT_NUDGE.format(n=totals.repeats)
                    elif self._finished:
                        break  # finish with nothing left to run: the turn is over
                node = await run.next(node)
                if totals.stuck and isinstance(node, ModelRequestNode):
                    self._emit(Text(text=REPEAT_STOP_TEXT.format(n=totals.repeats), message_id=None, anchor=None))
                    unsent = node.request
                    break
            history[:] = run.all_messages()
            if unsent is not None and all(m is not unsent for m in history) and any(
                    isinstance(p, ToolReturnPart) for p in unsent.parts):
                history.append(unsent)
        return last

    def _keep_state(self, response: ModelResponse, calls: list[ToolCallPart]) -> None:
        """Remember the vendor's copy of this reply for each of its calls (stamped on their items)."""
        state = (response.provider_details or {}).get("provider_state")
        if not state and len(calls) > 1:
            state = _batch_state(calls)
        if state:
            for call in calls:
                self._states[call.tool_call_id] = state

    def _project(self, response: ModelResponse) -> None:
        thinking = "\n\n".join(p.content for p in response.parts if isinstance(p, ThinkingPart) and p.content)
        if thinking:
            self._emit(Reasoning(text=thinking))
        text = repair.text_of(response)
        if text.strip():
            self._emit(Text(text=text, message_id=response.provider_response_id, anchor=None))
        quota = (response.provider_details or {}).get("quota") or {}
        if quota.get("session_percent") is not None:
            self._emit(RateLimit(status="allowed", resets_at=None, kind="five_hour",
                                 utilization=float(quota["session_percent"]) / 100))
        if quota.get("weekly_percent") is not None:
            self._emit(RateLimit(status="allowed", resets_at=None, kind="seven_day",
                                 utilization=float(quota["weekly_percent"]) / 100))

    # -- model requests -------------------------------------------------------------

    def _tool_schemas(self) -> list[dict]:
        if self._schemas is None:
            from ..hosts import READ_ONLY, SERVER_SCOPES, for_grant

            if not self.ephemeral and self.tool_scope in SERVER_SCOPES:
                from agent.v2 import tools as _registered  # noqa: F401 - registers the tools
                from agent.v2.tools_registry import get_tools_schema

                from ..hosts import NOT_OFFERED

                # finish ends a turn here, as it did in Stimma's own loop (harnesses end turns on their own).
                hidden = (NOT_OFFERED - {repair.FINISH}) | getattr(self.grant, "hidden", frozenset())
                self._schemas = [s for s in get_tools_schema(self.tool_scope)
                                 if s["function"]["name"] not in hidden]
                self._read_only = set(READ_ONLY)
            else:
                # A scoped chat's or ephemeral fork's own tools: the list the MCP endpoint serves.
                hosted = for_grant(self.grant)
                self._schemas = [t.schema() for t in hosted]
                self._read_only = {t.name for t in hosted if t.read_only}
        return self._schemas

    def _tool_names(self) -> list[str]:
        return [s["function"]["name"] for s in self._tool_schemas()]

    def _agent_for_session(self) -> Agent:
        if self._agent is None:
            # Tools that change something run one at a time, in the model's order;
            # tools that only read may run side by side.
            schemas = self._tool_schemas()
            tools = [Tool.from_schema(self._tool_function(s["function"]["name"]), name=s["function"]["name"],
                                      description=s["function"].get("description") or "",
                                      json_schema=s["function"]["parameters"], takes_ctx=True,
                                      sequential=s["function"]["name"] not in self._read_only)
                     for s in schemas]
            allow_incomplete = not (self.ephemeral or (self.scoped and self.max_steps <= 1))
            model = repair.RepairModel(
                StimmaModel(self),
                visible=self._visible,
                on_finish=self._finish_requested,
                allow_incomplete_text=allow_incomplete,
            )
            self._agent = Agent(model, tools=tools, output_type=str, retries=1)
        return self._agent

    async def _mark_history(self) -> None:
        """Fix what this turn's history is, before it starts: every chat item so far, except the
        ones still waiting to go out as input (this turn's own go out as its prompt)."""
        if not self._include_history:
            self._upto = 0
            self._exclude = set()
            return
        if self._snapshot_upto is not None:
            self._upto = self._snapshot_upto
            self._exclude = set(self._snapshot_exclude or ())
            return
        from sqlalchemy import func, select

        from database import ChatItem, RuntimeInput

        async with _db(self.profile_id).async_session_maker() as session:
            self._upto = int(await session.scalar(select(func.coalesce(func.max(ChatItem.id), 0))
                                                  .where(ChatItem.chat_id == self.chat_id)) or 0)
            # Waiting to go out, or dropped (a scoped chat's request that never ran): not history.
            self._exclude = set((await session.execute(select(RuntimeInput.source_item_id).where(
                RuntimeInput.chat_id == self.chat_id, RuntimeInput.state.in_(("queued", "sent", "dropped")),
                RuntimeInput.source_item_id.is_not(None)))).scalars().all())

    async def _prefix_messages(self) -> list[dict]:
        """The conversation before this turn, rebuilt from chat items the way Stimma's own loop did."""
        if self._prefix is not None:
            return self._prefix
        if not self._include_history:
            self._prefix = [{"role": "system", "content": self._system_prompt}] if self._system_prompt else []
            return self._prefix
        from sqlalchemy import select

        from agent.v2.conversation import _compress_stale_items, _items_to_messages, _python_run_id, _read_prior_correction
        from database import ChatItem

        if self._upto is None:
            await self._mark_history()
        async with _db(self.profile_id).async_session_maker() as session:
            items = [item for item in (await session.execute(
                select(ChatItem).where(ChatItem.chat_id == self.chat_id, ChatItem.parent_item_id.is_(None),
                                       ChatItem.id <= self._upto, ChatItem.id > self._floor)
                .order_by(ChatItem.created_at.asc(), ChatItem.id.asc()))).scalars().all()
                if item.id not in self._exclude]
            if not self.ephemeral:
                await _compress_stale_items(items, session)
                self._python_runs.update({
                    item.tool_call_id: run_id for item in items
                    if item.item_type == "tool_call" and item.tool_call_id and (run_id := _python_run_id(item)) is not None
                })
            self._correction = _read_prior_correction(items)
            self._prefix = _items_to_messages(items, self._system_prompt)
        return self._prefix

    def _fit(self, messages: list[dict], window: int, overhead: int) -> list[dict]:
        from agent.v2.conversation import (
            _apply_token_budget,
            _estimate_tokens,
            _repair_tool_call_pairing,
            _trim_run_steps,
            compute_history_budget,
        )

        budget = compute_history_budget(window, _estimate_tokens(messages[:1])["system"], overhead)
        trimmed = _apply_token_budget(messages, budget=budget, correction=self._correction)
        changed = dropped = trimmed is not messages
        trimmed = [dict(m) for m in trimmed]
        # A long run sheds its oldest tool output first (that keeps the record of
        # what was done), and only then whole steps.
        if self._squeeze(trimmed, budget):
            changed = True
        untrimmed = trimmed
        trimmed = _trim_run_steps(untrimmed, budget=budget, correction=self._correction)
        dropped = dropped or trimmed is not untrimmed
        changed = changed or dropped
        if dropped and not self._dropped_noted:
            # Whole messages left out (not just old tool output shortened): the chat shows it once.
            self._dropped_noted = True
            self._emit(Compacted(trigger="trimmed"))
        _repair_tool_call_pairing(trimmed)
        if changed:
            # A provider continuing from its own stored copy would keep everything just removed.
            trimmed[0]["_stimma_replay_history"] = True
        return trimmed

    def _squeeze(self, messages: list[dict], budget: int) -> bool:
        """Stimma's run compression, for a run held in memory: replace the oldest large tool results
        (and superseded run_code source) with short placeholders, once the history passes the trigger.

        What was replaced stays replaced for the rest of the turn, and more is replaced only in
        chunks worth a cache miss, so the request's prefix rarely moves. Returns whether anything
        in ``messages`` (copies, never the cached prefix) was replaced.
        """
        from agent.v2.conversation import (
            RUN_COMPRESSION_EXEMPT_TOOLS,
            RUN_COMPRESSION_TARGET,
            RUN_COMPRESSION_TRIGGER,
            RUN_KEEP_RECENT_RESULTS,
            RUN_PRESSURE_CHUNK,
            TRUNCATION_MIN_CHARS,
            _code_placeholder,
            _stale_result_placeholder,
            _tokens_over_budget,
        )

        names: dict[str, str] = {}
        for message in messages:
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    names[call.get("id") or ""] = (call.get("function") or {}).get("name") or "tool"

        def apply() -> bool:
            applied = False
            for index, message in enumerate(messages):
                call_id = message.get("tool_call_id")
                if message.get("role") == "tool" and call_id in self._squeezed and isinstance(message.get("content"), str):
                    messages[index] = {**message, "content": self._squeezed[call_id]}
                    applied = True
                elif (message.get("role") == "assistant" and message.get("tool_calls")
                      and not message.get("_stimma_provider_state")):
                    calls = list(message["tool_calls"])
                    hit = False
                    for k, call in enumerate(calls):
                        if isinstance(call, dict) and call.get("id") in self._squeezed_code:
                            calls[k] = {**call, "function": {**(call.get("function") or {}),
                                                             "arguments": self._squeezed_code[call["id"]]}}
                            hit = True
                    if hit:
                        messages[index] = {**message, "tool_calls": calls}
                        applied = True
            return applied

        applied = apply()
        correction = self._correction
        if _tokens_over_budget(messages, int(budget * RUN_COMPRESSION_TRIGGER), correction) <= 0:
            return applied
        target = _tokens_over_budget(messages, int(budget * RUN_COMPRESSION_TARGET), correction)
        worth = max(budget, 0) // RUN_PRESSURE_CHUNK
        results = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if len(results) <= RUN_KEEP_RECENT_RESULTS:
            return applied
        protected_from = results[-RUN_KEEP_RECENT_RESULTS]
        last_code = next((c.get("id") for m in reversed(messages) for c in reversed(m.get("tool_calls") or [])
                          if isinstance(c, dict) and (c.get("function") or {}).get("name") == "run_code"), None)
        results_plan: dict[str, str] = {}
        code_plan: dict[str, str] = {}
        saved = 0
        for message in messages[:protected_from]:
            if saved >= target:
                break
            if message.get("role") == "tool":
                call_id = message.get("tool_call_id") or ""
                content = message.get("content")
                name = names.get(call_id, "tool")
                if (call_id in self._squeezed or not isinstance(content, str) or name in RUN_COMPRESSION_EXEMPT_TOOLS
                        or len(content) <= TRUNCATION_MIN_CHARS):
                    continue
                saved += len(content) // 3
                results_plan[call_id] = _stale_result_placeholder(name, content, self._python_runs.get(call_id))
            elif message.get("role") == "assistant" and not message.get("_stimma_provider_state"):
                # (A provider's own copy replays the call as issued, so editing it would save nothing.)
                for call in message.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") or {}
                    if function.get("name") != "run_code" or call.get("id") in (last_code, None) \
                            or call.get("id") in self._squeezed_code:
                        continue
                    try:
                        args = json.loads(function.get("arguments") or "{}")
                    except (TypeError, ValueError):
                        continue
                    code = args.get("code", "") if isinstance(args, dict) else ""
                    if code and not code.startswith("[Python"):
                        saved += len(code) // 4
                        args["code"] = _code_placeholder(code.count("\n") + 1)
                        code_plan[call["id"]] = json.dumps(args)
        if not (results_plan or code_plan) or saved < worth:
            return applied
        self._squeezed.update(results_plan)
        self._squeezed_code.update(code_plan)
        apply()
        log.info("run under context pressure: compressed old tool output", chat=self.chat_id,
                 items=len(results_plan) + len(code_plan), tokens=saved)
        return True

    async def complete(self, messages: list[ModelMessage]) -> ModelResponse:
        from contextlib import nullcontext

        from agent.v2.conversation import max_output_tokens, thinking_retry_ceiling
        from agent.v2.llm_options import agent_llm_options
        from llm import is_auto_tool_choice_unsupported_error, llm_completion
        from llm_resolver import ephemeral_plan_pacing, get_chat_llm_config

        pacing_ctx = ephemeral_plan_pacing() if self.ephemeral else nullcontext()
        with pacing_ctx:
            if self._turn_config is None:
                try:
                    if self.route.role == "agent":
                        self._turn_config = await get_chat_llm_config(
                            self.route.model_slug, role="agent", effort=self.route.effort)
                    else:
                        # A scoped chat runs on its kind's slot, resolved as that slot's other callers resolve it.
                        from llm_resolver import get_effective_llm_config
                        self._turn_config = await get_effective_llm_config(self.route.role, self.route.project_id)
                except Exception as exc:
                    if self.ephemeral and (
                        getattr(exc, "chatgpt_plan_error", None)
                        or getattr(exc, "code", None) in ("chatgpt_rate_limited", "chatgpt_not_signed_in")
                    ):
                        from .. import plan_pacing
                        plan_pacing.note("chatgpt", exc)
                    raise
            config = self._turn_config
            provider_kind = getattr(config, "provider_kind", None)
            if self.ephemeral and provider_kind == "chatgpt":
                from .. import plan_pacing
                plan_pacing.check("chatgpt")
            window = int(getattr(config, "max_context_tokens", None) or 128_000)
            key = _context_key(config)
            if CONTEXT_CAPS.get(key):
                window = min(window, CONTEXT_CAPS[key])
            prefix = await self._prefix_messages()
            tail = to_wire(messages, self._context_texts)
            learned = image_learned = False
            while True:
                tools = (self._tool_schemas() or None) if self.tools_enabled else None
                overhead = len(json.dumps(tools)) // 4 if tools else 0
                outgoing = self._fit([*prefix, *tail], window, overhead)
                # History and this turn each cap their own images; the request as a whole must too.
                image_cap = min(MAX_TAIL_IMAGES, IMAGE_CAPS.get(key, MAX_TAIL_IMAGES))
                _limit_images(outgoing, image_cap)
                self._going_out()
                try:
                    output_limit = getattr(config, "max_output_tokens", None)
                    # The prompt fits `window`; output may use the server's whole window,
                    # unless the server has shown it enforces less.
                    output_window = max(window, getattr(config, "server_context_tokens", None) or 0)
                    if CONTEXT_CAPS.get(key):
                        output_window = min(output_window, CONTEXT_CAPS[key])
                    budget = max_output_tokens(output_window, output_limit, reasoning=self._reasoning(config))
                    eff_max_tokens = (
                        min(self._max_tokens, budget)
                        if (self._max_tokens is not None and self._max_tokens > 0)
                        else budget
                    )
                    resp = await llm_completion(
                        config, outgoing, tools=tools, cacheable=True,
                        max_tokens=eff_max_tokens,
                        temperature=self._temperature,
                        session_id=f"chat-{self.chat_id}", small_call=False,
                        **agent_llm_options(enable_thinking=self.thinking))
                    # A fork keeps to its own budget; a chat turn may grow into the window's free room.
                    ceiling = (
                        budget if (self._max_tokens is not None or self.ephemeral)
                        else thinking_retry_ceiling(output_window, output_limit)
                    )
                    retry_budget = thinking_retry_budget(resp, eff_max_tokens, ceiling)
                    if retry_budget:
                        log.info("reply ran out while thinking; asking again with more room",
                                 chat=self.chat_id, max_tokens=eff_max_tokens, retry_max_tokens=retry_budget)
                        self._going_out()
                        resp = await llm_completion(
                            config, outgoing, tools=tools, cacheable=True,
                            max_tokens=retry_budget,
                            temperature=self._temperature,
                            session_id=f"chat-{self.chat_id}", small_call=False,
                            **agent_llm_options(enable_thinking=self.thinking))
                except Exception as exc:
                    if self.ephemeral and provider_kind == "chatgpt":
                        from .. import plan_pacing
                        plan_pacing.note("chatgpt", exc)
                    if tools and is_auto_tool_choice_unsupported_error(exc):
                        log.error("the local server rejected tool calling (it needs --enable-auto-tool-choice and "
                                  "--tool-call-parser); continuing without tools", chat=self.chat_id)
                        self.tools_enabled = False
                        continue
                    reported = reported_context_limit(exc)
                    if reported and reported < output_window and not learned:
                        # The server enforces a smaller window than its setting says: remember it, fit the
                        # request to it and ask once more.
                        CONTEXT_CAPS[key] = reported
                        log.warning("the model's server enforces a smaller context window; fitting to it",
                                    chat=self.chat_id, configured=output_window, enforced=reported)
                        window, learned = min(window, reported), True
                        continue
                    allowed = reported_image_limit(exc)
                    if allowed is not None and allowed < image_cap and not image_learned:
                        # Same for images: the server allows fewer per request than Stimma sends.
                        IMAGE_CAPS[key] = min(allowed, IMAGE_CAPS.get(key, allowed))
                        log.warning("the model's server allows fewer images per request; sending fewer",
                                    chat=self.chat_id, allowed=allowed)
                        image_learned = True
                        continue
                    raise
                break
            self.last_config = config
            response = to_response(resp, self.route.model_slug)
            response.provider_details["context_window"] = window
            return await self._unique_ids(response)

    async def _unique_ids(self, response: ModelResponse) -> ModelResponse:
        """Call ids the chat has used before get fresh ones (some servers count from zero every reply).

        "Used" means a call the runtime has a job for (run, refused or paused),
        or one in the chat's items. The provider's copy of the reply gets the
        same new ids, so the batch still replays as one.
        """
        calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        if not calls:
            return response
        ids = [c.tool_call_id for c in calls]
        if self.ephemeral:
            used: set[str] = set()
        else:
            from sqlalchemy import select

            from database import ChatItem, RuntimeJob

            async with _db(self.profile_id).async_session_maker() as session:
                used = set((await session.execute(select(RuntimeJob.tool_use_id).where(
                    RuntimeJob.chat_id == self.chat_id, RuntimeJob.tool_use_id.in_(ids),
                    RuntimeJob.deleted_at.is_(None)))).scalars().all())
                used |= set((await session.execute(select(ChatItem.tool_call_id).where(
                    ChatItem.chat_id == self.chat_id, ChatItem.tool_call_id.in_(ids)))).scalars().all())
        clash = (used | self._seen_ids) & set(ids)
        clash |= {i for i in ids if ids.count(i) > 1}
        if not clash:
            self._seen_ids.update(ids)
            return response
        renamed: list[tuple[str, str]] = []
        parts = []
        for part in response.parts:
            if isinstance(part, ToolCallPart):
                fresh = f"call_{uuid.uuid4().hex[:12]}" if part.tool_call_id in clash else part.tool_call_id
                renamed.append((part.tool_call_id, fresh))
                part = replace(part, tool_call_id=fresh)
            parts.append(part)
        self._seen_ids.update(new for _old, new in renamed)
        details = dict(response.provider_details or {})
        if isinstance(details.get("provider_state"), dict):
            details["provider_state"] = _renamed_state(details["provider_state"], renamed)
        return replace(response, parts=parts, provider_details=details)

    # -- tools ------------------------------------------------------------------------

    def _tool_function(self, name: str):
        async def call(ctx: RunContext, **args) -> Any:
            return await self._call_tool(name, ctx.tool_call_id, args)

        call.__name__ = name
        return call

    async def _call_tool(self, name: str, tool_use_id: str, args: dict) -> Any:
        from .. import admission, dispatch

        if repair.CUT_OFF_KEY in args:
            return repair.CUT_OFF_TEXT
        if repair.INVALID_ARGS_KEY in args:
            return f"Error: The arguments for {name} must be a JSON object, so the call was not run."
        from ..tool_calls import continuation_flags, injected_context

        self._emit(ToolUse(tool_use_id=tool_use_id, name=name))
        flags: list[bool] = []
        injected: list[str] = []
        token = continuation_flags.set(flags)
        loaded = injected_context.set(injected)
        try:
            receipt = await dispatch.call(self.grant, tool_use_id, name, args, model_slug=self.route.model_slug)
        finally:
            injected_context.reset(loaded)
            continuation_flags.reset(token)
        if flags:
            self._unfinished = True
        if injected:
            self._injections.extend(injected)
        if name in ("run_code", "run_file") and receipt.job_id is not None:
            self._python_runs[tool_use_id] = receipt.job_id
        if receipt.showed_media or (name == "show" and not receipt.is_error):
            self._shown = True
            if self._totals:
                self._totals.checkpoint()
        await self._stamp_state(tool_use_id)
        self._emit(ToolResultCommitted(tool_use_id=tool_use_id, is_error=receipt.is_error,
                                       text=receipt.summary(400)))
        if not self.ephemeral and admission.gate(self.grant.chat_key).fenced:
            self._halt = True  # a pause or Stop: the model is asked nothing more this turn
        return _tool_return(receipt)

    async def _stamp_state(self, tool_use_id: str) -> None:
        """The vendor's own copy of the reply, kept on the call's item so later turns replay it whole."""
        if self.ephemeral:
            return
        state = self._states.get(tool_use_id)
        if not state:
            return
        from sqlalchemy import select

        from database import ChatItem

        try:
            async with _db(self.profile_id).async_session_maker() as session:
                item = (await session.execute(select(ChatItem).where(
                    ChatItem.chat_id == self.chat_id, ChatItem.item_type == "tool_call",
                    ChatItem.tool_call_id == tool_use_id).order_by(ChatItem.id.desc()).limit(1))).scalar_one_or_none()
                if item is None:
                    return
                try:
                    metadata = json.loads(item.item_metadata or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                metadata["llm_provider_state"] = state
                item.item_metadata = json.dumps(metadata)
                await session.commit()
        except Exception:  # noqa: BLE001 - replay falls back to the call's own arguments
            log.warning("couldn't keep the reply's provider state on its call", chat=self.chat_id)


def _track_turn(session: PydanticSession, subtype: str, totals: _TurnTotals, started: float,
                failure: Optional[BaseException]) -> None:
    """One agent_turn_completed per turn (and agent_error on failure), as Stimma's own loop reported them."""
    if session.scoped or session.ephemeral:
        return  # a scoped chat or ephemeral fork reports its own turns
    try:
        from object_hash import salted_hash
        from telemetry import get_telemetry_client
        from telemetry_props import classify_agent_error, llm_config_fields

        client = get_telemetry_client()
        chat_hash = salted_hash(f"chat:{session.chat_id}")
        context = "flow" if session._agent_context == "flow" else "main"
        error_type = None
        if subtype == "interrupted":
            status = "cancelled"
        elif session._halt and failure is None:
            status = "paused_for_permission"  # ended at the step boundary for a card
        elif failure is not None:
            error_type = classify_agent_error(failure)
            status = "quota_exceeded" if error_type == "quota_exceeded" else "failed"
            client.track("agent_error", {"errorType": error_type, "chatHash": chat_hash, "agentContext": context},
                         category="chat")
            gate = _gate_for(failure)
            if gate:
                client.track("gate_encountered", {"gate": gate, "surface": "agent"}, category="account")
        else:
            from refusal_detection import is_refusal
            status = "completed"
            if is_refusal(totals.last_text or None):
                status, error_type = "failed", "refusal"
        props = {"chatHash": chat_hash, **llm_config_fields(session.last_config),
                 "durationMs": int((time.monotonic() - started) * 1000), "toolCallCount": totals.tool_calls,
                 "status": status, "agentContext": context}
        if error_type:
            props["errorType"] = error_type
        client.track("agent_turn_completed", props, category="chat")
    except Exception:  # noqa: BLE001 - telemetry never affects a turn
        pass


def _gate_for(failure: BaseException) -> Optional[str]:
    from llm_http import QuotaExceededError
    from llm_resolver import LLMInsufficientBalanceError, LLMNotConfiguredError

    if isinstance(failure, QuotaExceededError):
        return "quota_exhausted"
    if isinstance(failure, LLMInsufficientBalanceError):
        return "tier_required"
    if isinstance(failure, LLMNotConfiguredError):
        return "signin_required"
    return None


def _tool_return(receipt) -> Any:
    texts = [c.get("text", "") for c in receipt.content if c.get("type") == "text"]
    images = [c for c in receipt.content if c.get("type") == "image"]
    if not images:
        return "\n".join(t for t in texts if t)
    parts: list = [t for t in texts if t]
    for image in images:
        try:
            parts.append(BinaryContent(data=base64.b64decode(image["data"]),
                                       media_type=image.get("mimeType") or "image/jpeg"))
        except (KeyError, ValueError):
            continue
    return parts


# -- attaching a session to a chat's actor ---------------------------------------------------


async def attach(actor, db_session, chat, route) -> bool:
    """Make sure the actor has an in-process session for this turn. Never seeded (history is rebuilt)."""
    from ..mcp.grants import grants
    from ..prompts import system_prompt
    from ..tool_calls import execution_workspace_dir, tool_scope

    from .. import forks, scoped

    workspace = str(execution_workspace_dir(chat))
    scope = tool_scope(chat)
    kind = scoped.kind_of(chat)
    current = actor.session
    reuse = (isinstance(current, PydanticSession) and not current._closed and actor.route == route
             and current.tool_scope == scope and grants.is_live(actor.grant) and not actor.tools_lost)
    if not reuse:
        await actor.close()
        from ..chat_tasks import hidden
        _token, grant = grants.issue_chat(profile_id=actor.profile_id, chat_id=actor.chat_id, workspace_dir=workspace,
                                          tool_scope=scope, generation=actor.generation, model_slug=route.model_slug,
                                          hidden=hidden(chat))
        current = PydanticSession(profile_id=actor.profile_id, chat_id=actor.chat_id, grant=grant, route=route,
                                  tool_scope=scope)
        if kind is not None:
            current.scoped = True
            current.thinking = kind.thinking
            current.max_steps = kind.max_steps or MAX_STEPS
        actor.session, actor.grant, actor.route, actor.tools_lost = current, grant, route, False
    actor.session_row_id = None  # nothing to resume: the chat items are the session
    if await forks.expire_pending(db_session, actor.chat_id):
        await db_session.commit()
    from .. import actor as actor_module
    if kind is None:
        await actor_module._prepare_workspace(workspace, chat)
        context = "flow" if chat.flow_id is not None else "main"
    else:
        context = kind.correlation
    current.begin_turn(system_prompt=await system_prompt(db_session, chat), agent_context=context,
                       floor=scoped.history_floor(chat),
                       temperature=kind.temperature if kind is not None else None)
    # The context block isn't part of the rebuilt history, so every turn carries it.
    actor.context_digest = None
    return False
