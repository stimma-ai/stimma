"""
Unified LLM abstraction layer.

Single entry point for all LLM calls. Normalizes responses from any
OpenAI-compatible provider (vLLM, Together, DashScope, OpenRouter, OpenAI, etc.)
into a consistent LLMResponse shape.

Usage:
    from llm import llm_completion, llm_complete_text, llm_complete_vision, LLMResponse

    # Full response (agent, tools, thinking)
    resp = await llm_completion(config, messages=messages, tools=tools)
    resp.content      # clean text, thinking stripped
    resp.thinking     # reasoning/thinking if present
    resp.tool_calls   # normalized tool calls
    resp.finish_reason

    # Simple text (prompt enhancement, etc.)
    text = await llm_complete_text(config, messages=messages, max_tokens=500)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from config import LLMConfig
from core.logging import get_logger
from llm_http import (
    acompletion as _raw_acompletion,
    QuotaExceededError,
    ContentFilteredError,
    EntitlementError,
    classify_provider_http_error,
    is_auto_tool_choice_unsupported_error,
)

log = get_logger(__name__)
_ACCEPTANCE_LLM_URL = "stimma://acceptance-llm"

# Re-export for callers that need these
__all__ = [
    "LLMResponse",
    "ToolCall",
    "FinishReason",
    "Usage",
    "QuotaExceededError",
    "ContentFilteredError",
    "EntitlementError",
    "classify_provider_http_error",
    "is_auto_tool_choice_unsupported_error",
    "llm_completion",
    "llm_complete_text",
    "llm_complete_vision",
    "llm_complete_batch",
]


# ──────────────────────────────────────────────────────────────────────
# Types
# ──────────────────────────────────────────────────────────────────────

class FinishReason(str, Enum):
    STOP = "stop"
    LENGTH = "length"
    TOOL_CALLS = "tool_calls"
    CONTENT_FILTER = "content_filter"
    ERROR = "error"
    UNKNOWN = "unknown"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON string
    extra_content: Optional[Dict[str, Any]] = field(default=None, repr=False)

    def parsed_arguments(self) -> Any:
        return json.loads(self.arguments)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    reasoning_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # OpenAI-compatible providers count cached tokens inside prompt_tokens;
    # Anthropic-shaped usage reports them separately.
    cached_tokens_in_prompt: bool = False

    @property
    def context_tokens(self) -> int:
        """Size of the prompt this call actually sent."""
        if self.cached_tokens_in_prompt:
            return self.prompt_tokens
        return self.prompt_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens


@dataclass
class Quota:
    """Stimma Cloud quota usage, piggybacked on LLM responses."""
    session_percent: Optional[float] = None
    weekly_percent: Optional[float] = None


@dataclass
class LLMResponse:
    """Normalized response from any OpenAI-compatible endpoint."""
    content: str = ""
    thinking: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: FinishReason = FinishReason.STOP
    usage: Usage = field(default_factory=Usage)
    quota: Optional[Quota] = None
    model: str = ""
    elapsed_seconds: float = 0.0
    tokens_per_second: float = 0.0
    # Opaque provider-native continuation data. This is persisted only on
    # assistant tool-call turns and replayed verbatim to the same transport.
    provider_state: Optional[Dict[str, Any]] = field(default=None, repr=False)
    # Where the time went, for calls that run a plan's own program (queued, start, model, total ms).
    timings: Optional[Dict[str, int]] = field(default=None, repr=False)
    _raw: object = field(default=None, repr=False)


# ──────────────────────────────────────────────────────────────────────
# Normalization
# ──────────────────────────────────────────────────────────────────────

_THINKING_TAGS = ['think', 'thinking', 'thought', 'analysis', 'reasoning']

_SPECIAL_TOKENS_RE = re.compile(
    r'<\|(?:begin_of_box|end_of_box|user|assistant|system|endoftext|call|response|im_start|im_end|im_sep)\|>',
    re.IGNORECASE,
)


_THINKING_TAG_RE = re.compile(
    r'<(/?)(?:' + '|'.join(_THINKING_TAGS) + r')>', re.IGNORECASE,
)


def _split_thinking_content(text: str) -> tuple[str, Optional[str]]:
    """Separate tagged reasoning, including a template-prefilled opening tag.

    An unmatched closer means the template supplied the opener: everything
    before it is reasoning. An unclosed opener means generation ended while
    reasoning, so that suffix must never become answer text.
    """
    if not text:
        return text, None
    visible: list[str] = []
    reasoning: list[str] = []
    depth = 0
    cursor = 0
    for match in _THINKING_TAG_RE.finditer(text):
        segment = text[cursor:match.start()]
        if match.group(1):
            if depth == 0:
                reasoning.extend(visible)
                visible.clear()
            reasoning.append(segment)
            depth = max(0, depth - 1)
        else:
            (reasoning if depth else visible).append(segment)
            depth += 1
        cursor = match.end()
    (reasoning if depth else visible).append(text[cursor:])
    content = _SPECIAL_TOKENS_RE.sub('', ''.join(visible))
    content = re.sub(r'\n\s*\n\s*\n+', '\n\n', content).strip()
    thinking = ''.join(reasoning).strip() or None
    return content, thinking


def strip_thinking_tags(text: str) -> str:
    """Return answer text only, excluding complete or partial reasoning blocks."""
    return _split_thinking_content(text)[0]


def _stringify_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return ""


def _acceptance_program(messages: List[Dict[str, Any]]) -> Optional[str]:
    """Fluent's slot reader expects a reading back as JSON. Answer with the plainest valid
    one: every slot something whose only kind is its own words, every list a label, so runs
    work end to end."""
    system = next((_stringify_message_content(m.get("content")) for m in messages if m.get("role") == "system"), "")
    if not system.startswith("You read the parts of an image prompt"):
        return None
    user = next((_stringify_message_content(m.get("content")) for m in messages if m.get("role") == "user"), "")
    slots = [{"n": int(n), "kind": "free", "label": words.strip()[:40] or "Slot", "lead": "",
              "free": {"about": words.strip(), "lists": []}}
             for n, words in re.findall(r"⟨(\d+): ([^⟩]*)⟩", user)]
    lists = [{"n": int(n), "label": f"List {n}"} for n in dict.fromkeys(re.findall(r"\{L(\d+): ", user))]
    return json.dumps({"slots": slots, "lists": lists})


def _acceptance_response(config: LLMConfig, messages: List[Dict[str, Any]],
                         tools: Optional[List[Dict]] = None) -> LLMResponse:
    program = _acceptance_program(messages)
    last_user = ""
    for message in reversed(messages):
        # Runtime context is deliberately represented as a user message so
        # providers with a single system prompt can receive it. It is not
        # the user's request, though: echo the last authored user turn in
        # the deterministic acceptance response.
        if message.get("role") == "user" and message.get("name") != "_stimma_context":
            last_user = _stringify_message_content(message.get("content")).strip()
            break
    acceptance_matches = re.findall(r"acceptance[^\n]{0,180}", last_user, flags=re.IGNORECASE)
    if acceptance_matches:
        last_user = acceptance_matches[-1].strip()
    if len(last_user) > 180:
        last_user = last_user[:177].rstrip() + "..."
    content = program or f"Acceptance dummy reply: {last_user or 'ready'}"
    prompt_tokens = max(1, sum(len(_stringify_message_content(m.get("content"))) for m in messages) // 4)
    completion_tokens = max(1, len(content) // 4)
    return LLMResponse(
        content=content,
        finish_reason=FinishReason.STOP,
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
        model=config.get_model() or "acceptance-llm",
        elapsed_seconds=0.001,
        tokens_per_second=float(completion_tokens) * 1000,
    )


def _extract_reasoning_field(message) -> Optional[str]:
    """Extract reasoning from provider-specific response fields."""
    for attr in ('reasoning_content', 'reasoning', 'thinking'):
        val = getattr(message, attr, None)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _plain_value(value: Any) -> Any:
    """Convert llm_http's attribute wrappers back to JSON-compatible values."""
    if isinstance(value, list):
        return [_plain_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain_value(item) for key, item in value.items()}
    if hasattr(value, "__dict__"):
        return {key: _plain_value(item) for key, item in vars(value).items()}
    return value


def _normalize_finish_reason(raw: str | None) -> FinishReason:
    if not raw:
        return FinishReason.UNKNOWN
    mapping = {
        "stop": FinishReason.STOP,
        "length": FinishReason.LENGTH,
        "max_tokens": FinishReason.LENGTH,
        "tool_calls": FinishReason.TOOL_CALLS,
        "function_call": FinishReason.TOOL_CALLS,
        "content_filter": FinishReason.CONTENT_FILTER,
    }
    return mapping.get(raw.lower(), FinishReason.UNKNOWN)


def _normalize_response(raw_response) -> LLMResponse:
    """Normalize an _Obj response from acompletion into LLMResponse.

    Handles all provider quirks:
    - reasoning_content / reasoning / thinking fields
    - Thinking tags in content
    - Minimax duplicate content/reasoning
    - Tool calls normalization
    - Usage with reasoning_tokens
    """
    choice = raw_response.choices[0]
    message = choice.message

    # --- Content & thinking ---
    raw_content = getattr(message, 'content', None) or ""
    content, tagged_thinking = _split_thinking_content(raw_content)
    thinking = _extract_reasoning_field(message)
    # Recover answer text misplaced in a reasoning field only when an explicit
    # closing boundary identifies it. Formatting changes alone are not evidence.
    if thinking:
        closers = [match for match in _THINKING_TAG_RE.finditer(thinking) if match.group(1)]
        if closers:
            boundary = closers[-1].end()
            recovered, trailing_thinking = _split_thinking_content(thinking[boundary:])
            if not content:
                content = recovered
            thinking = _THINKING_TAG_RE.sub('', thinking[:boundary]).strip()
            if trailing_thinking:
                thinking = "\n".join(filter(None, [thinking, trailing_thinking]))
            thinking = thinking or None
    if tagged_thinking:
        thinking = (
            thinking + "\n" + tagged_thinking
            if thinking and thinking != tagged_thinking
            else tagged_thinking
        )

    # Some providers duplicate the reasoning field into content.
    if content and thinking and content.strip() == thinking.strip():
        content = ""

    # --- Tool calls ---
    tool_calls = []
    raw_tool_calls = getattr(message, 'tool_calls', None)
    if raw_tool_calls:
        for tc in raw_tool_calls:
            fn = getattr(tc, 'function', None)
            if fn:
                # Some servers omit call ids. Mint one here, before the batch
                # state below is built, so results persisted under this id
                # still match the replayed batch.
                arguments = getattr(fn, 'arguments', '{}')
                if arguments is not None and not isinstance(arguments, str):
                    # Some servers send parsed arguments; the rest of the
                    # agent stores and validates them as JSON text.
                    arguments = json.dumps(_plain_value(arguments))
                tool_calls.append(ToolCall(
                    id=getattr(tc, 'id', None) or f"call_{uuid.uuid4().hex[:12]}",
                    name=getattr(fn, 'name', ''),
                    arguments=arguments,
                    extra_content=_plain_value(getattr(tc, 'extra_content', None)),
                ))

    # --- Usage ---
    raw_usage = getattr(raw_response, 'usage', None)
    usage = Usage()
    if raw_usage:
        usage.prompt_tokens = getattr(raw_usage, 'prompt_tokens', 0) or 0
        usage.completion_tokens = getattr(raw_usage, 'completion_tokens', 0) or 0
        usage.total_tokens = getattr(raw_usage, 'total_tokens', 0) or 0
        details = getattr(raw_usage, 'completion_tokens_details', None)
        if details:
            usage.reasoning_tokens = getattr(details, 'reasoning_tokens', 0) or 0
        # Prompt caching fields (Anthropic via Stimma Cloud proxy, or OpenAI)
        usage.cache_creation_input_tokens = getattr(raw_usage, 'cache_creation_input_tokens', 0) or 0
        usage.cache_read_input_tokens = getattr(raw_usage, 'cache_read_input_tokens', 0) or 0
        if not usage.cache_read_input_tokens:
            # OpenAI-compatible spelling (OpenAI, Fireworks, vLLM):
            # usage.prompt_tokens_details.cached_tokens
            prompt_details = getattr(raw_usage, 'prompt_tokens_details', None)
            if prompt_details:
                usage.cache_read_input_tokens = getattr(prompt_details, 'cached_tokens', 0) or 0
                usage.cached_tokens_in_prompt = True

    # Extract Stimma Cloud quota if present (injected by llm_http from response headers)
    quota = None
    raw_quota = getattr(raw_response, '_stimma_quota', None)
    if raw_quota:
        quota = Quota(
            session_percent=getattr(raw_quota, 'session_percent', None),
            weekly_percent=getattr(raw_quota, 'weekly_percent', None),
        )

    provider_state = _plain_value(getattr(message, '_stimma_provider_state', None))
    if not provider_state and (
        len(tool_calls) > 1 or any(call.extra_content for call in tool_calls)
    ):
        provider_state = {
            "kind": "openai_chat_tool_batch",
            "tool_calls": [{
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
                **({"extra_content": call.extra_content} if call.extra_content else {}),
            } for call in tool_calls],
        }

    return LLMResponse(
        content=content,
        thinking=thinking,
        tool_calls=tool_calls,
        finish_reason=_normalize_finish_reason(getattr(choice, 'finish_reason', None)),
        usage=usage,
        quota=quota,
        model=getattr(raw_response, 'model', ''),
        provider_state=provider_state,
        _raw=raw_response,
    )


def _normalize_parallel_tool_history(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Replay one provider tool batch before any injected user context.

    Agent tool calls are persisted call/result/call/result so the UI can show
    execution as it happens. Native and OpenAI-compatible provider protocols
    instead require the original assistant batch followed by every matching
    tool result. Skill context is user-shaped, so leaving it interleaved makes
    the provider see a new turn before the batch is complete.
    """
    normalized: List[Dict[str, Any]] = []
    index = 0

    while index < len(messages):
        message = messages[index]
        if message.get("role") != "assistant":
            normalized.append(message)
            index += 1
            continue

        calls = message.get("tool_calls") or []
        state = message.get("_stimma_provider_state")
        if isinstance(state, dict) and state.get("kind") == "openai_chat_tool_batch":
            state_calls = state.get("tool_calls")
            if isinstance(state_calls, list) and state_calls:
                calls = state_calls
        elif isinstance(state, dict) and state.get("kind") == "anthropic_message":
            state_calls = []
            for block in state.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                state_calls.append({
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input") or {}),
                    },
                })
            if state_calls:
                calls = state_calls

        call_ids = [call.get("id") for call in calls if isinstance(call, dict) and call.get("id")]
        if len(call_ids) < 2:
            normalized.append(message)
            index += 1
            continue

        expected = set(call_ids)
        results: Dict[str, Dict[str, Any]] = {}
        context: List[Dict[str, Any]] = []
        cursor = index + 1
        while cursor < len(messages) and len(results) < len(expected):
            candidate = messages[cursor]
            role = candidate.get("role")
            if role == "tool" and candidate.get("tool_call_id") in expected:
                results[candidate["tool_call_id"]] = candidate
            elif role == "user" and candidate.get("name") == "_stimma_context":
                context.append(candidate)
            elif role == "assistant":
                duplicate_ids = {
                    call.get("id")
                    for call in candidate.get("tool_calls") or []
                    if isinstance(call, dict) and call.get("id")
                }
                if not duplicate_ids or not duplicate_ids.issubset(expected):
                    break
            else:
                break
            cursor += 1

        if len(results) != len(expected):
            normalized.append(message)
            index += 1
            continue

        batch_message = dict(message)
        batch_message["tool_calls"] = calls
        normalized.append(batch_message)
        normalized.extend(results[call_id] for call_id in call_ids)
        normalized.extend(context)
        index = cursor

    return normalized


def _malformed_tool_retry_kwargs(
    raw_response: Any,
    kwargs: Dict[str, Any],
) -> Dict[str, Any] | None:
    """Lower reasoning only after a provider explicitly rejects its own tool call.

    Gemini 3.1 Pro can return ``MALFORMED_FUNCTION_CALL`` at medium/high effort
    for a valid parallel tool request while producing the same calls correctly
    at low effort. Preserve the complete tool surface and retry once instead of
    exposing an empty assistant turn to the agent.
    """
    malformed = False
    for choice in getattr(raw_response, "choices", None) or []:
        finish = str(getattr(choice, "finish_reason", "") or "").upper()
        if "MALFORMED_FUNCTION_CALL" in finish:
            malformed = True
            break
    if not malformed or not kwargs.get("tools"):
        return None

    extra = dict(kwargs.get("extra_body") or {})
    changed = False
    if extra.get("reasoning_effort") not in (None, "low"):
        extra["reasoning_effort"] = "low"
        changed = True
    reasoning = extra.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort") not in (None, "low"):
        extra["reasoning"] = {**reasoning, "effort": "low"}
        changed = True
    if not changed:
        return None

    retry = dict(kwargs)
    retry["extra_body"] = extra
    return retry


# ──────────────────────────────────────────────────────────────────────
# Local-endpoint extras (content policy, extra system prompt, reasoning method)
# ──────────────────────────────────────────────────────────────────────

# Stimma Cloud injects its own content policy server-side and resolves these
# extras itself; only self-hosted (BYOAI) endpoints get them applied here.
_CLOUD_HOSTS = ("stimma.ai",)


def _is_local_endpoint(api_base: Optional[str]) -> bool:
    if not api_base:
        return False
    return not any(h in api_base for h in _CLOUD_HOSTS)


def _reasoning_wire_params(method: Optional[str], enabled: bool) -> Dict[str, Any]:
    """Request params that toggle thinking for a given reasoning-control method."""
    if not method or method == "none":
        return {}
    if method == "reasoning_effort":
        # "none" is a real off on vLLM / LM Studio (not just dialed-down "low");
        # always-on reasoners ignore it without erroring.
        return {"reasoning_effort": "high" if enabled else "none"}
    if method == "openrouter":
        # OpenRouter's unified reasoning param has a real off-switch (unlike
        # reasoning_effort, whose floor is "low"). Use it so plain calls truly
        # skip reasoning instead of just dialing it down.
        return {"reasoning": {"effort": "high"}} if enabled else {"reasoning": {"enabled": False}}
    if method == "enable_thinking":
        return {"chat_template_kwargs": {"enable_thinking": enabled}}
    if method == "think":
        return {"think": enabled}
    if method == "reasoning_budget":
        return {"reasoning_budget": -1 if enabled else 0}
    return {}


def _merge_extra_body(base: Optional[Dict], override: Optional[Dict]) -> Optional[Dict]:
    """Shallow-merge, with one level of dict-merge for nested dicts (e.g.
    chat_template_kwargs). ``override`` wins on conflicts."""
    if not base and not override:
        return None
    result: Dict[str, Any] = {
        k: (dict(v) if isinstance(v, dict) else v) for k, v in (base or {}).items()
    }
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            merged = dict(result[k])
            merged.update(v)
            result[k] = merged
        else:
            result[k] = v
    return result or None


def _apply_endpoint_reasoning(
    config: LLMConfig, extra_body: Optional[Dict], thinking: Optional[Dict]
) -> Optional[Dict]:
    """Merge the endpoint's fixed extra_body with caller params, and translate the
    caller's thinking intent into this model's reasoning-control dialect.

    The agent expresses thinking on/off via ``chat_template_kwargs.enable_thinking``
    (from ``agent_llm_options``) or the Anthropic ``thinking`` param. When the
    endpoint has a detected/configured reasoning method, swap that generic signal
    for the method-specific param so the model actually honors it.
    """
    effective = _merge_extra_body(getattr(config, "extra_body", None), extra_body)

    control = getattr(config, "reasoning_control", None)
    if control:
        ctk = (effective or {}).get("chat_template_kwargs")
        intent = True if thinking else None
        if isinstance(ctk, dict) and "enable_thinking" in ctk:
            intent = bool(ctk["enable_thinking"])
        if isinstance(effective, dict) and isinstance(ctk, dict):
            ctk.pop("enable_thinking", None)
            if not ctk:
                effective.pop("chat_template_kwargs", None)
        if intent is None:
            intent = True
        level = (
            getattr(config, "reasoning_level", None)
            or (
                getattr(config, "reasoning_default", None)
                if intent
                else getattr(config, "reasoning_quick_task", None)
            )
        )
        if not intent:
            level = getattr(config, "reasoning_quick_task", None) or level
        wire_levels = getattr(config, "reasoning_wire_levels", {}) or {}
        wire = wire_levels.get(level)
        params: Dict[str, Any] = {}
        if control in {"openai_effort", "fireworks_effort"}:
            # A model can be switched manually from a boolean thinking control
            # to reasoning_effort. Do not carry the old False/True wire value
            # into a parameter whose protocol is a string effort level.
            if not isinstance(wire, str):
                wire = "none" if level == "off" else level
            params = {"reasoning_effort": wire}
        elif control == "stimma_normalized":
            params = {"reasoning": {"effort": level}}
        elif control == "openrouter_effort":
            if not isinstance(wire, str):
                wire = "none" if level == "off" else level
            # Off uses OpenRouter's explicit switch rather than an effort.
            params = (
                {"reasoning": {"enabled": False}}
                if level == "off" or wire == "none"
                else {"reasoning": {"effort": wire}}
            )
        elif control == "reasoning_enabled":
            # Only off is sent; any other level keeps the provider's default.
            params = {"reasoning": {"enabled": False}} if level == "off" else {}
        elif control == "enable_thinking":
            params = {"chat_template_kwargs": {"enable_thinking": bool(wire)}}
        elif control == "think":
            params = {"think": bool(wire)}
        elif control == "reasoning_budget":
            params = {"reasoning_budget": int(wire or 0)}
        elif control == "anthropic_adaptive_default":
            params = (
                {"thinking": {"type": "disabled"}}
                if level == "off"
                else {"output_config": {"effort": wire}}
            )
        elif control == "anthropic_adaptive_optional":
            params = {} if level == "off" else {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": wire},
            }
        elif control == "anthropic_adaptive_required":
            params = {"output_config": {"effort": wire}}
        elif control == "anthropic_budget_tokens" and int(wire or 0) > 0:
            params = {"thinking": {"type": "enabled", "budget_tokens": int(wire)}}
        return _merge_extra_body(effective, params)

    method = getattr(config, "reasoning_method", None)
    if not method or method == "none":
        # No known reasoning control for this endpoint: never leak the
        # generic vLLM-dialect flag to the wire — strict OpenAI-compatible
        # providers (e.g. Fireworks) reject unknown fields with a 400.
        if isinstance(effective, dict):
            ctk = effective.get("chat_template_kwargs")
            if isinstance(ctk, dict):
                ctk.pop("enable_thinking", None)
                if not ctk:
                    effective.pop("chat_template_kwargs", None)
        return effective or None

    # Derive intent: explicit Anthropic thinking, or the enable_thinking flag.
    intent: Optional[bool] = True if thinking else None
    ctk = (effective or {}).get("chat_template_kwargs")
    if isinstance(ctk, dict) and "enable_thinking" in ctk:
        intent = bool(ctk["enable_thinking"])
    if intent is None:
        return effective

    # Drop the generic enable_thinking flag in favor of the method-specific param.
    if method != "enable_thinking" and isinstance(effective, dict):
        ctk = effective.get("chat_template_kwargs")
        if isinstance(ctk, dict):
            ctk.pop("enable_thinking", None)
            if not ctk:
                effective.pop("chat_template_kwargs", None)

    return _merge_extra_body(effective, _reasoning_wire_params(method, intent))


async def _inject_local_system(
    config: LLMConfig, messages: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Fold Stimma's content policy (if enabled) and any extra system prompt
    into a single leading system message. Stable text at the front keeps prompt
    caching intact.

    These extras are merged into the conversation's existing system message
    rather than prepended as additional system messages: some chat templates
    (e.g. stricter Qwen builds) permit only one system message at index 0 and
    return 400 "System message must be at the beginning" on a second one. One
    merged system message is accepted everywhere."""
    extras: List[str] = []
    if getattr(config, "content_policy_enabled", True):
        try:
            from content_policy import get_content_policy
            policy = await get_content_policy()
            if policy:
                extras.append(policy)
        except Exception as e:
            log.warning(f"content policy injection skipped: {e}")
    extra_prompt = (getattr(config, "extra_system_prompt", "") or "").strip()
    if extra_prompt:
        extras.append(extra_prompt)
    if not extras:
        return messages

    merged_extra = "\n\n".join(extras)
    msgs = list(messages)
    # Merge into the leading system message if there is one; otherwise add a
    # single system message at the front.
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        head = dict(msgs[0])
        head["content"] = f"{merged_extra}\n\n{head['content']}"
        return [head] + msgs[1:]
    return [{"role": "system", "content": merged_extra}] + msgs


# ──────────────────────────────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────────────────────────────

async def _call_kwargs(
    config: LLMConfig,
    messages: List[Dict[str, Any]],
    *,
    tools: Optional[List[Dict]] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    thinking: Optional[Dict] = None,
    extra_body: Optional[Dict] = None,
    cacheable: bool = False,
    session_id: Optional[str] = None,
    apply_endpoint_extras: bool = True,
) -> Dict[str, Any]:
    """The raw call's arguments for one request (llm_completion, llm_stream_text)."""
    model = config.get_model()
    api_key = config.get_api_key()
    api_base = config.get_api_base()
    # Self-hosted endpoints: apply content policy, extra system prompt, fixed
    # extra_body, and reasoning-method translation. Cloud handles its own.
    has_reasoning_control = bool(getattr(config, "reasoning_control", None))
    reasoning_method = getattr(config, "reasoning_method", None)
    if apply_endpoint_extras and (has_reasoning_control or reasoning_method):
        extra_body = _apply_endpoint_reasoning(config, extra_body, thinking)
        if has_reasoning_control or (reasoning_method and reasoning_method != "none"):
            thinking = None
    elif apply_endpoint_extras and getattr(config, "extra_body", None):
        extra_body = _merge_extra_body(config.extra_body, extra_body)
    if apply_endpoint_extras and _is_local_endpoint(api_base):
        messages = await _inject_local_system(config, messages)
        # Reasoning is controlled via extra_body for local endpoints; the
        # Anthropic-style `thinking` param is meaningless here and some gateways
        # (OpenRouter) 400 when it's sent alongside their reasoning param.
        thinking = None

    kwargs: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "api_key": api_key,
        "api_base": api_base,
        "cacheable": cacheable,
        "provider_kind": getattr(config, "provider_kind", None),
    }
    if session_id:
        kwargs["session_id"] = session_id
    if tools:
        kwargs["tools"] = tools
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if temperature is not None:
        kwargs["temperature"] = temperature
    if thinking:
        kwargs["thinking"] = thinking
    if extra_body:
        kwargs["extra_body"] = extra_body

    return kwargs


async def llm_completion(
    config: LLMConfig,
    messages: List[Dict[str, Any]],
    *,
    tools: Optional[List[Dict]] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    thinking: Optional[Dict] = None,
    extra_body: Optional[Dict] = None,
    cacheable: bool = False,
    session_id: Optional[str] = None,
    apply_endpoint_extras: bool = True,
    small_call: bool = True,
) -> LLMResponse:
    """Make an LLM call and return a normalized response.

    This is the primary entry point for callers that need the full response
    (agent loop, tool calling, thinking extraction).

    Args:
        cacheable: Signal that this request is part of a multi-turn conversation
            with a stable message prefix. Enables prompt caching on supported
            providers (Anthropic explicit caching, OpenAI automatic prefix caching).
        small_call: Anything but a chat turn. On a subscription plan small calls
            take turns (agent_runtime.plan_pacing); a chat turn passes False.
    """
    from llm_resolver import refuse_under_lockdown
    refuse_under_lockdown(config)  # before any pacing turn or request
    api_base = config.get_api_base()
    messages = _normalize_parallel_tool_history(messages)
    if os.environ.get("STIMMA_TEST_PROVIDER") and api_base == _ACCEPTANCE_LLM_URL:
        return _acceptance_response(config, messages, tools)
    from agent_runtime import small_calls
    if small_calls.handles(config):
        # Claude and Antigravity plans have no API to call: their own program answers.
        return await small_calls.complete(config, messages, tools=tools, thinking=thinking, extra_body=extra_body)
    kwargs = await _call_kwargs(config, messages, tools=tools, max_tokens=max_tokens, temperature=temperature,
                                thinking=thinking, extra_body=extra_body, cacheable=cacheable, session_id=session_id,
                                apply_endpoint_extras=apply_endpoint_extras)

    start = time.time()
    from agent_runtime import plan_pacing
    paced = small_call and plan_pacing.paces(getattr(config, "provider_kind", None))
    turn = None
    if paced:
        await plan_pacing.acquire(config.provider_kind)
        turn = plan_pacing.in_turn(config.provider_kind)   # each request it sends counts
    try:
        raw = await _raw_acompletion(**kwargs)
        retry_kwargs = _malformed_tool_retry_kwargs(raw, kwargs)
        if retry_kwargs is not None:
            log.warning(
                "Provider produced a malformed function call; retrying the same "
                "tool request once at low reasoning effort"
            )
            raw = await _raw_acompletion(**retry_kwargs)
    except Exception as exc:
        if paced:
            plan_pacing.note(config.provider_kind, exc)
        raise
    finally:
        if turn is not None:
            plan_pacing.end_turn(turn)
        if paced:
            plan_pacing.release(config.provider_kind)
    elapsed = time.time() - start

    resp = _normalize_response(raw)

    # Attach timing
    resp.elapsed_seconds = elapsed
    if resp.usage.completion_tokens and elapsed > 0:
        resp.tokens_per_second = resp.usage.completion_tokens / elapsed
    log.debug(
        f"LLM: {resp.model} {elapsed:.2f}s — "
        f"{resp.usage.prompt_tokens}in {resp.usage.completion_tokens}out ({resp.tokens_per_second:.0f} tok/s)"
    )

    return resp


async def llm_complete_text(
    config: LLMConfig,
    messages: List[Dict[str, Any]],
    *,
    max_tokens: int = 500,
    temperature: float = 0.3,
    enable_thinking: bool = False,
    retry_reasoning: bool = True,
) -> str:
    """Make a completion call and return just the text content.

    Thinking is requested OFF by default (prompt enhancement, etc.); pass
    enable_thinking=True for callers that want the model to reason first — slower,
    but can improve quality on weaker models. Strips tags either way. Uses the
    shared agent_llm_options so the thinking dialect matches the agent loop.
    If reasoning exhausts the budget before an answer, retry once with a larger
    budget (retry_reasoning=False: callers with a small, bounded answer return "" instead,
    so a reply that reasons anyway never runs for minutes). Reasoning is never returned
    as answer text.
    """
    from agent.v2.llm_options import agent_llm_options
    resp = await llm_completion(
        config, messages,
        max_tokens=max_tokens,
        temperature=temperature,
        **agent_llm_options(enable_thinking=enable_thinking),
    )
    # Some models reason even when thinking is disabled. Output budgets include
    # that trace, so a tiny formatting task can exhaust its budget before the
    # answer starts. Retry once with room for reasoning; return only content.
    if retry_reasoning and not resp.content and resp.finish_reason == FinishReason.LENGTH and resp.thinking:
        retry_budget = min(8192, max(2048, max_tokens * 4))
        if retry_budget > max_tokens:
            resp = await llm_completion(
                config, messages,
                max_tokens=retry_budget,
                temperature=temperature,
                **agent_llm_options(enable_thinking=enable_thinking),
            )
            max_tokens = retry_budget
    if resp.content:
        return resp.content

    budget_exhausted = resp.finish_reason == FinishReason.LENGTH and bool(resp.thinking)
    log.warning(
        "LLM: no text content in response",
        model=resp.model,
        finish_reason=str(resp.finish_reason),
        max_tokens=max_tokens,
        completion_tokens=resp.usage.completion_tokens,
        reasoning_chars=len(resp.thinking or ""),
        cause=(
            "reasoning consumed the entire token budget before any answer — this "
            "model reasons even when asked not to (reasoning can't be disabled on "
            "it); raise max_tokens or use a model whose reasoning is controllable"
            if budget_exhausted
            else "model returned neither content nor reasoning"
        ),
    )
    return ""


async def llm_stream_text(
    config: LLMConfig,
    messages: List[Dict[str, Any]],
    *,
    max_tokens: int = 500,
    temperature: float = 0.3,
    enable_thinking: bool = False,
    cacheable: bool = False,
    session_id: Optional[str] = None,
    emit_thinking_heartbeat: bool = False,
    usage_out: Optional[Dict[str, Any]] = None,
    small_call: bool = True,
):
    """Stream a completion's text: an async iterator of content deltas, with the same request as
    llm_complete_text (reasoning off by default, the endpoint's reasoning dialect, content policy
    and extra system prompt). Raises llm_http.StreamUnsupported before any delta where this
    provider or endpoint can't stream here; the caller then asks llm_complete_text for the whole
    reply. Sets no deadline: the caller enforces its own.

    On the ChatGPT plan a small call takes its turn from agent_runtime.plan_pacing as
    llm_completion's does, and holds it until the stream ends; while it waits for the turn,
    ``emit_thinking_heartbeat`` yields ``""`` now and then (waiting on the plan is not a stall).
    ``usage_out``: filled with the reply's usage where the provider reports it."""
    from agent.v2.llm_options import agent_llm_options
    from llm_http import StreamUnsupported, astream_chat
    from llm_resolver import refuse_under_lockdown
    refuse_under_lockdown(config)
    if os.environ.get("STIMMA_TEST_PROVIDER") and config.get_api_base() == _ACCEPTANCE_LLM_URL:
        raise StreamUnsupported("acceptance")
    from agent_runtime import plan_pacing, small_calls
    if small_calls.handles(config):
        raise StreamUnsupported("plan")
    kwargs = await _call_kwargs(config, _normalize_parallel_tool_history(messages), max_tokens=max_tokens,
                                temperature=temperature, cacheable=cacheable, session_id=session_id,
                                **agent_llm_options(enable_thinking=enable_thinking))
    if emit_thinking_heartbeat:
        kwargs["emit_thinking_heartbeat"] = True
    if usage_out is not None:
        kwargs["usage_out"] = usage_out
    import contextlib
    kind = getattr(config, "provider_kind", None)
    paced = small_call and plan_pacing.paces(kind)
    if paced:
        acquiring = asyncio.ensure_future(plan_pacing.acquire(kind))
        try:
            while not acquiring.done():
                await asyncio.wait({acquiring}, timeout=_PACED_HEARTBEAT_SECONDS)
                if not acquiring.done() and emit_thinking_heartbeat:
                    yield ""
            acquiring.result()
        except BaseException:
            acquiring.cancel()
            try:
                await acquiring
            except BaseException:
                pass
            else:   # the turn came while this call was going away: pass it on
                plan_pacing.release(kind)
            raise
        kwargs["plan_turn"] = plan_pacing.turn_of(kind)   # each request it sends counts
    try:
        async with contextlib.aclosing(astream_chat(**kwargs)) as stream:
            async for delta in stream:
                yield delta
    except Exception as exc:
        if paced:
            plan_pacing.note(kind, exc)
        raise
    finally:
        if paced:
            plan_pacing.release(kind)


# How often a stream waiting for its plan's turn says it is alive (llm_stream_text).
_PACED_HEARTBEAT_SECONDS = 5.0


async def llm_complete_vision(
    config: LLMConfig,
    prompt: str,
    image_b64: str,
    *,
    max_tokens: int = 500,
    temperature: float = 0.3,
) -> tuple[Optional[str], Optional[str]]:
    """Make a vision completion call with an image.

    Returns (result, error) tuple.
    """
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
            ],
        }
    ]
    try:
        text = await llm_complete_text(config, messages, max_tokens=max_tokens, temperature=temperature)
        return text, None
    except asyncio.TimeoutError:
        return None, "Request timeout"
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        log.error(f"LLM Vision: {error_msg}")
        return None, error_msg


async def llm_complete_batch(
    config: LLMConfig,
    prompts: List[str],
    *,
    max_tokens: int = 500,
    temperature: float = 0.3,
    max_concurrency: int = 50,
) -> List[tuple[Optional[str], Optional[str]]]:
    """Make multiple text completion calls in parallel.

    Returns list of (result, error) tuples in same order as input.
    """
    semaphore = asyncio.Semaphore(max_concurrency)

    async def complete_one(prompt: str) -> tuple[Optional[str], Optional[str]]:
        async with semaphore:
            try:
                messages = [{"role": "user", "content": prompt}]
                result = await llm_complete_text(
                    config, messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                return result, None
            except asyncio.TimeoutError:
                return None, "Request timeout"
            except Exception as e:
                return None, f"{type(e).__name__}: {str(e)}"

    tasks = [complete_one(p) for p in prompts]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    return [
        (None, f"{type(r).__name__}: {r}") if isinstance(r, Exception) else r
        for r in results
    ]
