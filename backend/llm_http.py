"""
Low-level HTTP client for OpenAI-compatible chat completion endpoints.

Handles the raw HTTP POST to /chat/completions, auth headers, token refresh,
and error detection. All response normalization lives in llm.py.
"""
import asyncio
import contextlib
from copy import deepcopy
import random
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import httpx

from core.logging import get_logger
from llm_correlation import correlation_headers

log = get_logger(__name__)


# ──────────────────────────────────────────────────────────────────────
# Debug dump (off by default). Set STIMMA_LLM_DUMP=1 to dump every
# outbound request + raw response body under
# `<cache_dir>/llm_dumps/<ts>_<rand>_<model>_<session>/{request,response}.json`.
# Useful for diagnosing provider-side tool-call parser failures where the
# smoking gun is what bytes we actually put on the wire.
# ──────────────────────────────────────────────────────────────────────

def _dump_enabled() -> bool:
    v = os.environ.get("STIMMA_LLM_DUMP", "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _slug(s: str, limit: int = 60) -> str:
    s = s or "unknown"
    out = "".join(c if c.isalnum() or c in "-_." else "_" for c in s)
    return out[:limit]


def _dump_dir_for(model: str, session_id: Optional[str]) -> Optional[Path]:
    if not _dump_enabled():
        return None
    try:
        from app_dirs import get_cache_dir
        base = get_cache_dir() / "llm_dumps"
        ts = time.strftime("%Y%m%dT%H%M%S")
        name = f"{ts}_{uuid.uuid4().hex[:6]}_{_slug(model)}_{_slug(session_id or 'nosession', 40)}"
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception as e:
        log.warning(f"llm dump: failed to create dump dir: {e}")
        return None


def _dump_request(d: Path, url: str, body: dict, headers: dict,
                   cacheable: bool, session_id: Optional[str]):
    try:
        from cloud_runtime import redact_sensitive_headers
        safe_headers = redact_sensitive_headers(headers)
        payload = {
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "url": url,
            "headers": safe_headers,
            "cacheable": cacheable,
            "session_id": session_id,
            "body": body,
        }
        (d / "request.json").write_text(json.dumps(payload, indent=2, default=str))
        log.info(f"llm dump: wrote {d}")
    except Exception as e:
        log.warning(f"llm dump: request write failed: {e}")


def _dump_response(d: Path, resp: httpx.Response, label: str = "response"):
    try:
        raw_text = resp.text
    except Exception:
        raw_text = "<could not read body>"
    parsed = None
    try:
        parsed = resp.json()
    except Exception:
        pass
    try:
        payload = {
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "text": raw_text,
            "parsed": parsed,
        }
        (d / f"{label}.json").write_text(json.dumps(payload, indent=2, default=str))
    except Exception as e:
        log.warning(f"llm dump: response write failed: {e}")


class QuotaExceededError(Exception):
    """Raised when Stimma Cloud returns 429 with quota_exceeded error."""

    def __init__(
        self,
        message: str,
        session: dict | None = None,
        weekly: dict | None = None,
        upstream_message: str | None = None,
        upstream_metadata: object | None = None,
        upstream_status: int | None = None,
    ):
        super().__init__(message)
        self.session = session  # {"percentUsed": float, "resetsAt": str}
        self.weekly = weekly    # {"percentUsed": float, "resetsAt": str}
        # Raw upstream provider detail, surfaced behind a "Details" disclosure
        # in the chat UI. None on errors we ourselves synthesized.
        self.upstream_message = upstream_message
        self.upstream_metadata = upstream_metadata
        self.upstream_status = upstream_status


class ContentFilteredError(Exception):
    """Raised when the AI provider rejects a request due to content guidelines."""

    def __init__(
        self,
        message: str,
        upstream_message: str | None = None,
        upstream_metadata: object | None = None,
        upstream_status: int | None = None,
    ):
        super().__init__(message)
        self.upstream_message = upstream_message
        self.upstream_metadata = upstream_metadata
        self.upstream_status = upstream_status


class EntitlementError(Exception):
    """Raised when Stimma Cloud rejects an LLM request with type
    'insufficient_balance' (403) — the account has no spendable balance
    ('subscription_error' is the legacy pre-PAYG type, still recognized).

    Distinct from QuotaExceededError (abuse throttle) and from
    LLMUnavailableError/LLMInsufficientBalanceError in llm_resolver.py
    (raised before any request goes out, from locally cached balance state).
    This one is raised from the live response, so it also catches the case
    where the local balance cache is stale."""

    def __init__(self, message: str, upstream_status: int | None = None):
        super().__init__(message)
        self.upstream_status = upstream_status


class LLMConnectionError(Exception):
    """Raised when we can't reach the LLM endpoint at the transport level.

    Wraps httpx transport errors (ConnectError, ConnectTimeout, ReadTimeout, …)
    so the message names *what* we were trying to reach — "Stimma Cloud" or the
    user-configured local endpoint URL — instead of httpx's bare "All connection
    attempts failed", which gives no clue which machine is down.
    """

    def __init__(self, message: str, endpoint: str | None = None, is_cloud: bool = False):
        super().__init__(message)
        self.endpoint = endpoint
        self.is_cloud = is_cloud


class LLMStreamError(Exception):
    """Raised when a streamed response ends early or reports its own failure.

    Distinct from LLMConnectionError: the endpoint was reachable and answered,
    but the turn did not complete, so "could not reach this service" would be
    the wrong thing to tell the user.
    """

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def classify_provider_http_error(exc: Exception) -> tuple[str, str] | None:
    """Turn common BYO-provider failures into short, actionable UI copy."""
    # The ChatGPT-plan route has no API key and no per-token billing, so the
    # generic key/quota copy below would name things the user cannot act on.
    # Claude and Antigravity plan calls carry their typed error the same way.
    plan_error = getattr(exc, "chatgpt_plan_error", None) or getattr(exc, "plan_error", None)
    if plan_error:
        return plan_error
    if isinstance(exc, LLMConnectionError):
        if exc.is_cloud:
            return None
        return "provider_connection_failed", "Could not reach this service."
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    response = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        from privacy_lockdown import is_stimma_service_url
        if is_stimma_service_url(str(response.request.url)):
            return None
    except Exception:
        pass
    status = response.status_code
    try:
        detail = (response.text or "").lower()
    except Exception:
        detail = str(exc).lower()

    if status == 401:
        return "provider_invalid_key", "The provider rejected this API key."
    if status == 402 or (
        status == 403
        and any(term in detail for term in ("balance", "billing", "credit", "fund", "quota"))
    ):
        return "provider_insufficient_funds", "The provider declined this request for insufficient funds."
    if status == 404 and "model" in detail:
        return "provider_model_missing", "This model is no longer available from the provider."
    if status == 403:
        return "provider_access_denied", "The provider denied access to this model."
    if status == 429:
        return "provider_rate_limited", "The provider rate limit was reached."
    return None


def is_auto_tool_choice_unsupported_error(exc: Exception) -> bool:
    """Return True when provider rejects implicit/explicit auto tool choice."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return False

    response = getattr(exc, "response", None)
    if response is None or response.status_code != 400:
        return False

    try:
        error_text = response.text or ""
    except Exception:
        return False

    normalized = error_text.lower()
    return (
        "\"auto\" tool choice" in normalized
        and "--enable-auto-tool-choice" in normalized
        and "--tool-call-parser" in normalized
    )


class _Obj:
    """Lightweight dict-to-attribute wrapper for API responses."""
    def __init__(self, data: dict):
        for k, v in data.items():
            if isinstance(v, dict):
                setattr(self, k, _Obj(v))
            elif isinstance(v, list):
                setattr(self, k, [_Obj(i) if isinstance(i, dict) else i for i in v])
            else:
                setattr(self, k, v)

    def __repr__(self):
        return f"_Obj({vars(self)})"


_RESPONSES_TOOL_CALL_PREFIX = "sr_"


def _encode_responses_tool_call_id(response_id: str, call_id: str) -> str:
    """Carry the Responses continuation id through Stimma's persisted tool id.

    With no response id to carry (the ChatGPT-plan route does not store
    responses) the plain call id is kept: encoding a zero-length id produces a
    value ``_decode_responses_tool_call_id`` rejects, which would send the
    encoded string back as the call id and break tool pairing.
    """
    if not response_id:
        return call_id
    return f"{_RESPONSES_TOOL_CALL_PREFIX}{len(response_id)}_{response_id}{call_id}"


def _decode_responses_tool_call_id(value: str | None) -> tuple[str, str] | None:
    if not value or not value.startswith(_RESPONSES_TOOL_CALL_PREFIX):
        return None
    length_end = value.find("_", len(_RESPONSES_TOOL_CALL_PREFIX))
    if length_end < 0:
        return None
    try:
        response_length = int(value[len(_RESPONSES_TOOL_CALL_PREFIX):length_end])
    except ValueError:
        return None
    response_start = length_end + 1
    response_end = response_start + response_length
    if response_length <= 0 or response_end >= len(value):
        return None
    return value[response_start:response_end], value[response_end:]


class LLMProviderHTTPError(httpx.HTTPStatusError):
    """An HTTP rejection with bounded diagnostics for tool results and UI details.

    Keep the default exception summary generic. Callers can explicitly surface
    the sanitized upstream fields without serializing the request or response.
    """

    def __init__(self, resp: httpx.Response):
        super().__init__(
            f"The AI provider rejected the request (HTTP {resp.status_code}).",
            request=resp.request,
            response=resp,
        )
        self.upstream_status = resp.status_code
        self.upstream_message, self.upstream_metadata = _provider_error_details(resp)


def _safe_provider_detail(value: object, resp: httpx.Response, *, limit: int) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value)
    # Providers sometimes echo credentials in validation errors. Redact known
    # request secrets as well as common credential formats before truncating.
    for name, value in resp.request.headers.items():
        if name.lower() in {
            "authorization", "proxy-authorization", "x-api-key", "api-key",
            "cf-access-client-id", "cf-access-client-secret",
        }:
            if value:
                text = text.replace(value, "[redacted]")
                if name.lower().endswith("authorization"):
                    token = value.split(" ", 1)[-1]
                    if token:
                        text = text.replace(token, "[redacted]")
    text = re.sub(r"(?i)\b(?:Bearer|Basic)\s+[^\s,;\"<>]+", "[redacted]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[redacted]", text)
    text = re.sub(
        r"(?i)\b((?:api[_ -]?key|access[_ -]?token|password|secret)\s*[=:]\s*)"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
        r"\1[redacted]", text,
    )
    text = re.sub(r"(?i)(?:https?|wss?)://[^\s<>\"']+", "[URL]", text)
    text = re.sub(r"(?i)data:[^\s<>\"']+", "[data]", text)
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    text = " ".join("".join(c for c in text if c.isprintable() or c.isspace()).split())
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return text or None


def _provider_error_details(resp: httpx.Response) -> tuple[str | None, dict]:
    """Read common provider envelopes, retaining only useful diagnostic fields."""
    try:
        body = json.loads(resp.text)
    except (ValueError, httpx.ResponseNotRead):
        body = None
    error = body.get("error", body) if isinstance(body, dict) else None
    metadata = {}
    if isinstance(error, dict):
        message = error.get("message") or error.get("detail")
        for key in ("type", "code", "param"):
            value = error.get(key)
            safe = _safe_provider_detail(value, resp, limit=160)
            if safe is not None:
                metadata[key] = value if isinstance(value, int) and str(value) == safe else safe
    elif isinstance(error, str):
        message = error
    else:
        # A proxy's HTML error page is not useful model feedback.
        try:
            message = resp.text if body is None else None
        except httpx.ResponseNotRead:
            message = None
        if message and re.match(r"\s*<(?:!doctype|html|head|body)\b", message, re.IGNORECASE):
            message = None
    return _safe_provider_detail(message, resp, limit=1000), metadata


def _provider_http_error(resp: httpx.Response, *, provider: str) -> LLMProviderHTTPError:
    """Build an LLMProviderHTTPError and log only status + sanitized error type/code."""
    err = LLMProviderHTTPError(resp)
    meta = err.upstream_metadata or {}
    meta_parts = [f"{k}={v}" for k, v in meta.items() if k in ("type", "code", "param")]
    suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    log.error(f"{provider} API error {resp.status_code}{suffix}")
    return err


def _message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _responses_input_content(content, *, assistant: bool = False):
    if isinstance(content, str):
        return content
    result = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "image_url" and isinstance(block.get("image_url"), dict):
            result.append({"type": "input_image", "image_url": block["image_url"].get("url", "")})
        else:
            result.append({
                "type": "output_text" if assistant else "input_text",
                "text": block.get("text", ""),
            })
    return result


def _responses_continuation(messages: list[dict]) -> tuple[str, int] | None:
    response_id: str | None = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            message.get("role") == "user"
            and message.get("name") != "_stimma_context"
        ):
            break
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            decoded = _decode_responses_tool_call_id(call.get("id"))
            if decoded:
                response_id = decoded[0]
                break
        if response_id:
            break
    if not response_id:
        return None

    # One Responses output can contain several parallel function calls. The
    # app persists them call/result/call/result and can interleave user-shaped
    # skill injections between results. Find the first call from the same
    # response across that whole persisted batch; stopping at an injected user
    # message drops earlier outstanding calls and makes Responses reject the
    # continuation as incomplete.
    matching_indexes = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "assistant"
        and any(
            (decoded := _decode_responses_tool_call_id(call.get("id"))) is not None
            and decoded[0] == response_id
            for call in message.get("tool_calls") or []
        )
    ]
    return response_id, min(matching_indexes)


def _to_responses_request(
    model: str,
    messages: list[dict],
    kwargs: dict,
    *,
    store: bool = True,
) -> dict:
    # ``previous_response_id`` continuation only exists for stored responses.
    # The ChatGPT-plan route does not store them, so that route replays the
    # full conversation each turn instead.
    # Compaction also replays: the stored chain still holds what was removed.
    replay_history = any(message.get("_stimma_replay_history") for message in messages)
    continuation = _responses_continuation(messages) if store and not replay_history else None
    source = messages[continuation[1]:] if continuation else messages
    if continuation:
        # Responses requires every outstanding function_call_output before
        # accepting new user content. Skill injections are represented as user
        # messages in history, so preserve them after the complete output set.
        source = (
            [message for message in source if message.get("role") == "tool"]
            + [message for message in source if message.get("role") != "tool"]
        )
    input_items: list[dict] = []
    for message in source:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            decoded = _decode_responses_tool_call_id(message.get("tool_call_id"))
            input_items.append({
                "type": "function_call_output",
                "call_id": decoded[1] if decoded else message.get("tool_call_id", ""),
                "output": _responses_input_content(message.get("content")),
            })
            continue
        calls = message.get("tool_calls") or []
        if role == "assistant" and calls:
            if not continuation:
                text = _message_text(message.get("content"))
                if text:
                    input_items.append({"role": "assistant", "content": text})
                for call in calls:
                    decoded = _decode_responses_tool_call_id(call.get("id"))
                    fn = call.get("function") or {}
                    input_items.append({
                        "type": "function_call",
                        "call_id": decoded[1] if decoded else call.get("id", ""),
                        "name": fn.get("name", ""),
                        "arguments": fn.get("arguments", "{}"),
                    })
            continue
        input_items.append({
            "role": role,
            "content": _responses_input_content(message.get("content"), assistant=role == "assistant"),
        })

    body: dict = {"model": model, "input": input_items, "store": store}
    instructions = "\n\n".join(
        _message_text(message.get("content"))
        for message in messages
        if message.get("role") == "system" and _message_text(message.get("content"))
    )
    if instructions:
        body["instructions"] = instructions
    if continuation:
        body["previous_response_id"] = continuation[0]
    if kwargs.get("max_tokens") is not None:
        body["max_output_tokens"] = kwargs["max_tokens"]
    extra = dict(kwargs.get("extra_body") or {})
    effort = extra.pop("reasoning_effort", None)
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    body.update(extra)
    if kwargs.get("tools"):
        body["tools"] = [
            {
                "type": "function",
                "name": tool["function"]["name"],
                "description": tool["function"].get("description", ""),
                "parameters": tool["function"].get("parameters", {"type": "object", "properties": {}}),
                "strict": False,
            }
            for tool in kwargs["tools"]
        ]
    if kwargs.get("tool_choice"):
        choice = kwargs["tool_choice"]
        body["tool_choice"] = (
            choice if isinstance(choice, str)
            else {"type": "function", "name": choice["function"]["name"]}
        )
    return body


def _responses_usage(data: dict) -> dict:
    """A Responses reply's usage in the chat-completions shape."""
    usage = data.get("usage") or {}
    output_details = usage.get("output_tokens_details") or {}
    return {
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "total_tokens": usage.get("total_tokens", 0),
        "completion_tokens_details": {"reasoning_tokens": output_details.get("reasoning_tokens", 0)},
        "prompt_tokens_details": {"cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)},
    }


def _responses_to_chat(data: dict, requested_model: str) -> _Obj:
    output = data.get("output") or []
    text = "".join(
        part.get("text", "")
        for item in output if item.get("type") == "message"
        for part in item.get("content") or [] if part.get("type") == "output_text"
    )
    # A refusal comes as its own content part: kept apart from the text, never read as the answer.
    refusal = "".join(
        str(part.get("refusal") or "")
        for item in output if item.get("type") == "message"
        for part in item.get("content") or [] if part.get("type") == "refusal"
    )
    calls = [item for item in output if item.get("type") == "function_call"]
    reasoning = "\n".join(
        part.get("text", "")
        for item in output if item.get("type") == "reasoning"
        for part in item.get("summary") or [] if part.get("text")
    )
    message: dict = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [{
            "id": _encode_responses_tool_call_id(data.get("id", ""), call.get("call_id") or call.get("id", "")),
            "type": "function",
            "function": {"name": call.get("name", ""), "arguments": call.get("arguments", "{}")},
        } for call in calls]
    if reasoning:
        message["reasoning_content"] = reasoning
    if refusal:
        message["refusal"] = refusal
        if not text:
            log.warning("The model refused the request", model=requested_model, refusal=refusal[:300])
    chat_usage = _responses_usage(data)
    finish = "tool_calls" if calls else "stop"
    if data.get("status") == "incomplete" and (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens":
        finish = "length"
    return _Obj({
        "id": data.get("id", ""), "model": requested_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": chat_usage,
    })


async def _acompletion_openai_responses(
    *, model, messages, api_key, api_base,
    store: bool = True,
    extra_headers: dict | None = None,
    provider_label: str = "OpenAI",
    **kwargs,
) -> _Obj:
    url = f"{api_base.rstrip('/')}/responses"
    body = _to_responses_request(model, messages, kwargs, store=store)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    if extra_headers:
        headers.update(extra_headers)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, read=600.0, connect=10.0)) as client:
        resp = await client.post(url, json=body, headers=headers)
    if resp.status_code >= 400:
        raise _provider_http_error(resp, provider=provider_label)
    return _responses_to_chat(resp.json(), model)


# Terminal Responses stream events. Each carries the complete Response
# object, so the non-streaming normalizer can be reused as-is.
_RESPONSES_TERMINAL_EVENTS = {
    "response.completed",
    "response.incomplete",
    "response.failed",
}


def _responses_stream_error(payload: dict) -> str:
    """Human-readable reason from a failed/error stream event."""
    error = payload.get("error") or (payload.get("response") or {}).get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return "The provider ended the response with an error."


# Responses fields the ChatGPT-plan route rejects outright. Output length and
# sampling are governed by the plan; there is no stored conversation to
# continue from, so history is replayed each turn.
CHATGPT_REJECTED_FIELDS = (
    "background", "conversation", "max_output_tokens", "max_tool_calls",
    "metadata", "moderation", "multi_agent", "prompt", "prompt_cache_retention",
    "previous_response_id", "safety_identifier", "temperature", "top_logprobs",
    "top_p", "truncation", "user",
)
# Hosted tools (image generation, file search, code interpreter, MCP,
# tool search...) are unavailable on this route; only the app's own tools run.
_CHATGPT_TOOL_TYPES = {"function", "custom", "namespace"}

_CHATGPT_DENIED_CODES = {
    "subscription_sharing_route_not_supported",
    "chatpass_v2_scope_not_authorized",
    "chatpass_v2_invalid_authorization_context",
}
_CHATGPT_UNAVAILABLE_CODES = {
    "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
}
# Transient server-side failures: OpenAI's own capacity, not the request.
_CHATGPT_OVERLOADED_CODES = {
    "server_is_overloaded", "slow_down", "server_error", "internal_server_error",
    "service_unavailable", "overloaded",
}


def chatgpt_plan_error(status: int | None, code: str | None) -> tuple[str, str] | None:
    """Map a ChatGPT-plan failure to a typed error code and short copy."""
    if code == "subscription_sharing_usage_limit_exceeded" or (code is None and status == 429):
        return "chatgpt_rate_limited", "ChatGPT plan limit reached."
    if code == "subscription_sharing_user_not_eligible":
        return (
            "chatgpt_plan_denied",
            "This ChatGPT plan isn't supported. Sign in with a Plus or Pro account.",
        )
    if code == "subscription_sharing_invalid_user" or (code is None and status == 401):
        return "chatgpt_not_signed_in", "ChatGPT sign-in expired. Sign in again in Settings."
    if code in _CHATGPT_DENIED_CODES or (code is None and status in {402, 403}):
        return "chatgpt_plan_denied", "ChatGPT plan does not allow this request."
    if code in _CHATGPT_UNAVAILABLE_CODES or (code is None and status == 503):
        return "chatgpt_unavailable", "ChatGPT is busy. Try again in a moment."
    if code == "subscription_sharing_unsupported_capability":
        return "chatgpt_unsupported", "Your ChatGPT plan can't run this request."
    if code in _CHATGPT_OVERLOADED_CODES or (code is None and status in {500, 502, 504, 529}):
        return "chatgpt_overloaded", "ChatGPT is overloaded right now. Try again in a moment."
    if status == 401:
        return "chatgpt_not_signed_in", "ChatGPT sign-in expired. Sign in again in Settings."
    if status == 429:
        return "chatgpt_rate_limited", "ChatGPT plan limit reached."
    return None


class ChatGPTPlanHTTPError(LLMProviderHTTPError):
    """An HTTP rejection on the ChatGPT-plan route, with its typed plan error."""

    def __init__(self, resp: httpx.Response):
        super().__init__(resp)
        code = (self.upstream_metadata or {}).get("code")
        self.plan_code = code if isinstance(code, str) else None
        self.chatgpt_plan_error = chatgpt_plan_error(resp.status_code, self.plan_code)


class ChatGPTPlanStreamError(LLMStreamError):
    """A ChatGPT-plan turn that failed after the stream opened.

    ``transient`` marks a server-side failure (overload, internal error) that
    says nothing about the request, so the same request can be sent again.
    """

    def __init__(self, message: str, code: str | None):
        super().__init__(message)
        self.plan_code = code
        self.transient = _transient_stream_failure(message, code)
        if code:
            self.chatgpt_plan_error = chatgpt_plan_error(None, code)
        else:
            self.chatgpt_plan_error = None
        if self.chatgpt_plan_error is None and self.transient:
            self.chatgpt_plan_error = (
                "chatgpt_overloaded", "ChatGPT is overloaded right now. Try again in a moment.",
            )


def _transient_stream_failure(message: str, code: str | None) -> bool:
    if code in _CHATGPT_OVERLOADED_CODES or code in _CHATGPT_UNAVAILABLE_CODES:
        return True
    if code:
        return False
    # Some failures arrive with a message and no code.
    text = (message or "").lower()
    return "overloaded" in text or "try again later" in text


def _stream_error_code(payload: dict) -> str | None:
    error = payload.get("error") or (payload.get("response") or {}).get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if code is None:
        code = payload.get("code")
    return code if isinstance(code, str) and code else None


def _limit_resets_at(seconds: object) -> str | None:
    try:
        value = float(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=value)).isoformat()


def _note_chatgpt_limit(resets_at: str | None) -> None:
    try:
        import chatgpt_auth
        chatgpt_auth.note_usage_limit(resets_at=resets_at)
    except Exception as e:  # never let bookkeeping mask the real error
        log.warning("Could not record the ChatGPT usage limit", reason=str(e))


def chatgpt_request_body(model: str, messages: list[dict], kwargs: dict) -> dict:
    """A Responses body the ChatGPT-plan route accepts."""
    body = _to_responses_request(model, messages, kwargs, store=False)
    body["store"] = False
    body["stream"] = True
    for field in CHATGPT_REJECTED_FIELDS:
        body.pop(field, None)
    if "tools" in body:
        body["tools"] = [tool for tool in body["tools"] if tool.get("type") in _CHATGPT_TOOL_TYPES]
        if not body["tools"]:
            body.pop("tools")
            body.pop("tool_choice", None)
    return body


# Stream stall guards for streamed Responses (SSE) replies. httpx's read=600.0 resets on
# any wire byte (including empty lines / `: keepalive` comments), so without
# semantic-event and overall completion deadlines a wedged SSE stream (or
# retries of one) can hang past the runtime's 15-minute silent-turn watchdog.
_CHATGPT_STREAM_IDLE_TIMEOUT = 300.0
_CHATGPT_STREAM_TOTAL_TIMEOUT = 600.0
_BACKGROUND_CLEANUP_TASKS: set[asyncio.Task] = set()


def _finish_background_cleanup(task: asyncio.Task) -> None:
    _BACKGROUND_CLEANUP_TASKS.discard(task)
    if not task.cancelled():
        try:
            task.exception()
        except BaseException:
            pass


async def _await_bounded(coro, *, deadline: float, idle: float | None = None, transient_on_idle: bool = True):
    """Await ``coro`` within the call's overall ``deadline`` (monotonic) and, when given, ``idle`` seconds."""
    rem_total = deadline - time.monotonic()
    if rem_total <= 0:
        coro.close()
        raise LLMStreamError("The provider stream stalled before completing.", transient=False)
    hit_total = idle is None or rem_total <= idle
    limit = rem_total if hit_total else idle
    if limit <= 0:
        coro.close()
        raise LLMStreamError(
            "The provider stream stalled before completing.",
            transient=transient_on_idle and not hit_total and deadline - time.monotonic() > 0,
        )
    try:
        return await asyncio.wait_for(coro, timeout=limit)
    except asyncio.TimeoutError:
        raise LLMStreamError(
            "The provider stream stalled before completing.",
            transient=transient_on_idle and not hit_total and deadline - time.monotonic() > 0,
        ) from None


async def _close_bounded(coro, *, deadline: float, had_error: bool) -> None:
    rem = deadline - time.monotonic()
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, rem))
    except BaseException:
        _BACKGROUND_CLEANUP_TASKS.add(task)
        task.add_done_callback(_finish_background_cleanup)
        task.cancel()
        raise
    if not done:
        _BACKGROUND_CLEANUP_TASKS.add(task)
        task.add_done_callback(_finish_background_cleanup)
        if rem > 0:
            task.cancel()
        if not had_error:
            raise LLMStreamError("The provider stream stalled before completing.", transient=False)
        return
    try:
        task.result()
    except BaseException:
        if not had_error:
            raise
    if not had_error and rem <= 0:
        raise LLMStreamError("The provider stream stalled before completing.", transient=False)


# Reasoning stream events: the model is working, but nothing of the answer has arrived yet.
_RESPONSES_REASONING_EVENTS = {
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
}


async def _responses_sse(
    url: str,
    body: dict,
    headers: dict,
    *,
    deadline: float,
    label: str,
    http_error: Callable[[httpx.Response], BaseException],
    stream_error: Callable[[dict, str | None], BaseException],
    out: dict,
):
    """POST one streamed Responses request and read its SSE events as they arrive.

    Yields ``("text", delta)`` for each ``response.output_text.delta``, ``("refusal", delta)``
    for each ``response.refusal.delta`` and ``("reasoning", "")`` while the model reasons.
    On a terminal event sets ``out["response"]``: the Response, its output filled from the
    items collected along the way when the terminal event leaves it out (that event is not
    guaranteed to repeat the full output array). ``http_error`` builds the exception for an
    HTTP rejection (its body read), ``stream_error`` the one for an ``error`` or
    ``response.failed`` event (payload, code). Bounded by ``deadline`` overall and
    _CHATGPT_STREAM_IDLE_TIMEOUT between semantic events.
    """
    timeout = httpx.Timeout(300.0, read=600.0, connect=10.0)
    client = httpx.AsyncClient(timeout=timeout)
    client_exc = False
    final: dict | None = None
    items: list[dict] = []
    text_deltas: list[str] = []
    refusal_deltas: list[str] = []
    seen_types: list[str] = []
    try:
        stream_cm = client.stream("POST", url, json=body, headers=headers)
        resp = await _await_bounded(
            stream_cm.__aenter__(), deadline=deadline, idle=_CHATGPT_STREAM_IDLE_TIMEOUT, transient_on_idle=True,
        )
        stream_exc = False
        try:
            if resp.status_code >= 400:
                # The body has not been read yet on a streamed response.
                await _await_bounded(
                    resp.aread(), deadline=deadline, idle=_CHATGPT_STREAM_IDLE_TIMEOUT, transient_on_idle=False,
                )
                raise http_error(resp)

            idle_deadline = time.monotonic() + _CHATGPT_STREAM_IDLE_TIMEOUT
            lines_iter = resp.aiter_lines().__aiter__()
            while True:
                idle_rem = idle_deadline - time.monotonic()
                if idle_rem <= 0 or deadline - time.monotonic() <= 0:
                    log.warning(
                        f"{label} stream stalled before completion",
                        seen_types=seen_types, output_items=len(items), text_chunks=len(text_deltas),
                    )
                    raise LLMStreamError(
                        "The provider stream stalled before completing.",
                        transient=not items and not text_deltas and deadline - time.monotonic() > 0,
                    )
                try:
                    line = await _await_bounded(
                        lines_iter.__anext__(), deadline=deadline, idle=idle_rem,
                        transient_on_idle=not items and not text_deltas,
                    )
                except StopAsyncIteration:
                    break
                except LLMStreamError:
                    log.warning(
                        f"{label} stream timed out waiting for next event",
                        seen_types=seen_types, output_items=len(items), text_chunks=len(text_deltas),
                    )
                    raise

                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue

                event_type = payload.get("type")
                if not isinstance(event_type, str) or not event_type.strip():
                    continue
                if event_type.strip().lower() in ("ping", "keepalive"):
                    continue

                idle_deadline = time.monotonic() + _CHATGPT_STREAM_IDLE_TIMEOUT

                if event_type not in seen_types:
                    seen_types.append(event_type)

                if event_type in ("error", "response.failed"):
                    code = _stream_error_code(payload)
                    log.warning(
                        f"{label} stream failed",
                        code=code, event_type=event_type,
                        input_items=len(body.get("input") or []), output_items=len(items),
                    )
                    raise stream_error(payload, code)
                if event_type == "response.output_item.done":
                    item = payload.get("item")
                    if isinstance(item, dict):
                        items.append(item)
                    continue
                if event_type == "response.output_text.delta":
                    delta = payload.get("delta")
                    if isinstance(delta, str):
                        text_deltas.append(delta)
                        if delta:
                            yield "text", delta
                    continue
                if event_type == "response.refusal.delta":
                    delta = payload.get("delta")
                    if isinstance(delta, str):
                        refusal_deltas.append(delta)
                        if delta:
                            yield "refusal", delta
                    continue
                if event_type in _RESPONSES_REASONING_EVENTS:
                    yield "reasoning", ""
                    continue
                if event_type in _RESPONSES_TERMINAL_EVENTS:
                    response = payload.get("response")
                    if isinstance(response, dict):
                        final = response
                        break
        except BaseException:
            stream_exc = True
            raise
        finally:
            await _close_bounded(stream_cm.__aexit__(None, None, None), deadline=deadline, had_error=stream_exc)
    except BaseException:
        client_exc = True
        raise
    finally:
        await _close_bounded(client.aclose(), deadline=deadline, had_error=client_exc)

    if final is None:
        # Ending without a terminal event means a truncated turn. Failing
        # loudly beats returning a silently empty assistant message.
        raise LLMStreamError("The provider ended the response before it completed.")

    if not final.get("output"):
        final = {**final, "output": items}
    if not final.get("output") and (text_deltas or refusal_deltas):
        # Last resort: the stream carried text but never a completed item.
        content = []
        if text_deltas:
            content.append({"type": "output_text", "text": "".join(text_deltas)})
        if refusal_deltas:
            content.append({"type": "refusal", "refusal": "".join(refusal_deltas)})
        final = {**final, "output": [{"type": "message", "content": content}]}
    if not final.get("output"):
        log.warning(f"{label} stream produced no output items", event_types=seen_types)
    out["response"] = final


def _chatgpt_headers(token: str) -> dict:
    import chatgpt_auth

    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {token}",
        "User-Agent": chatgpt_auth.USER_AGENT,
    }


def _chatgpt_http_error(resp: httpx.Response) -> ChatGPTPlanHTTPError:
    error = ChatGPTPlanHTTPError(resp)
    log.error(
        f"ChatGPT API error {resp.status_code}"
        + (f" (code={error.plan_code})" if error.plan_code else "")
    )
    if error.chatgpt_plan_error and error.chatgpt_plan_error[0] == "chatgpt_rate_limited":
        error.resets_at = _limit_resets_at(resp.headers.get("Retry-After"))
        _note_chatgpt_limit(error.resets_at)
    return error


def _chatgpt_stream_error(payload: dict, code: str | None) -> ChatGPTPlanStreamError:
    resets_at = None
    if code == "subscription_sharing_usage_limit_exceeded":
        error = payload.get("error") or (payload.get("response") or {}).get("error") or {}
        resets_at = _limit_resets_at(error.get("resets_in_seconds") if isinstance(error, dict) else None)
        _note_chatgpt_limit(resets_at)
    failed = ChatGPTPlanStreamError(_responses_stream_error(payload), code)
    failed.resets_at = resets_at
    return failed


def _openai_stream_error(payload: dict, code: str | None) -> LLMStreamError:
    message = _responses_stream_error(payload)
    return LLMStreamError(message, transient=_transient_stream_failure(message, code))


async def _refreshed_chatgpt_token(deadline: float, rejected: BaseException) -> str:
    """A fresh sign-in token after the plan rejected the one just resolved (HTTP 401)."""
    import chatgpt_auth

    try:
        return await _await_bounded(
            chatgpt_auth.get_access_token(force_refresh=True), deadline=deadline, transient_on_idle=False,
        )
    except chatgpt_auth.ChatGPTAuthError as refresh_err:
        if refresh_err.code == "chatgpt_rate_limited":
            from llm_resolver import LLMUnavailableError

            err = LLMUnavailableError(refresh_err.message, code=refresh_err.code, status_code=429)
            err.chatgpt_plan_error = (refresh_err.code, refresh_err.message)
            err.retry_after = refresh_err.retry_after
            raise err from refresh_err
        raise rejected


def _clear_chatgpt_limit() -> None:
    try:
        import chatgpt_auth

        chatgpt_auth.clear_usage_limit()
    except Exception:
        pass


async def _acompletion_chatgpt(
    *, model, messages, api_key, api_base=None, _deadline: float | None = None, **kwargs
) -> _Obj:
    """Responses call on the user's ChatGPT plan (Sign in with ChatGPT).

    Differs from the API-key Responses path in three ways:

    * requests are ``store: false``, so there is no ``previous_response_id``
      continuation and history is replayed each turn;
    * requests must stream, so the reply arrives as SSE and is reassembled;
    * the route rejects several Responses fields outright, so they are removed.

    The sign-in token only ever goes to OpenAI's public API: whatever base
    a saved connection names (an earlier build saved the ChatGPT backend) is
    ignored. Success means ``response.completed``; a usage limit can arrive as
    ``response.failed`` after streaming began.
    """
    import chatgpt_auth

    if api_base and api_base.rstrip("/") != chatgpt_auth.API_BASE_URL:
        log.warning("ChatGPT plan request ignored a saved endpoint; using OpenAI's API")
    url = chatgpt_auth.RESPONSES_URL
    body = chatgpt_request_body(model, messages, kwargs)
    deadline = _deadline if _deadline is not None else (time.monotonic() + _CHATGPT_STREAM_TOTAL_TIMEOUT)

    async def _call(token: str) -> _Obj:
        from agent_runtime import plan_pacing

        await _await_bounded(plan_pacing.attempt(), deadline=deadline, transient_on_idle=False)   # a small call's retries count against the plan's start rate
        out: dict = {}
        async with contextlib.aclosing(_responses_sse(
            url, body, _chatgpt_headers(token), deadline=deadline, label="ChatGPT",
            http_error=_chatgpt_http_error, stream_error=_chatgpt_stream_error, out=out,
        )) as events:
            async for _ in events:
                pass
        _clear_chatgpt_limit()
        return _responses_to_chat(out["response"], model)

    try:
        return await _call(api_key)
    except httpx.HTTPStatusError as e:
        if e.response is None or e.response.status_code != 401:
            raise
        # The token was resolved moments ago but was rejected — mint a fresh
        # one and retry once before telling the user to sign in.
        return await _call(await _refreshed_chatgpt_token(deadline, e))


async def _astream_responses(*, model, messages, api_key=None, api_base=None, provider_kind=None,
                             emit_thinking_heartbeat=False, usage_out: dict | None = None,
                             plan_turn: dict | None = None, **kwargs):
    """astream_chat for the Responses API: an OpenAI API key (``openai``) or the user's ChatGPT
    plan (``chatgpt``). Yields ``response.output_text.delta`` texts as they arrive (``""`` while
    the model reasons, when ``emit_thinking_heartbeat``). The request is the one the whole-reply
    path sends, streamed. Until the first text delta, a failure the whole-reply path would retry
    is retried here the same way (an expired plan token is refreshed once; each request a paced
    call sends counts, plan_pacing.attempt with ``plan_turn``); once text has been yielded, a
    failure raises. A refusal is logged and yields no text. ``usage_out`` receives the reply's
    usage (chat shape)."""
    chatgpt = provider_kind == "chatgpt"
    deadline = time.monotonic() + _CHATGPT_STREAM_TOTAL_TIMEOUT
    if chatgpt:
        import chatgpt_auth

        if api_base and api_base.rstrip("/") != chatgpt_auth.API_BASE_URL:
            log.warning("ChatGPT plan request ignored a saved endpoint; using OpenAI's API")
        url = chatgpt_auth.RESPONSES_URL
        body = chatgpt_request_body(model, messages, kwargs)
        label = "ChatGPT"
        http_error: Callable[[httpx.Response], BaseException] = _chatgpt_http_error
        stream_error: Callable[[dict, str | None], BaseException] = _chatgpt_stream_error
    else:
        url = f"{(api_base or 'https://api.openai.com/v1').rstrip('/')}/responses"
        body = _to_responses_request(model, messages, kwargs, store=True)
        body["stream"] = True
        label = "OpenAI"

        def http_error(resp: httpx.Response) -> BaseException:
            return _provider_http_error(resp, provider="OpenAI")

        stream_error = _openai_stream_error

    token = api_key
    refreshed = False
    attempt = 0
    while True:
        if chatgpt:
            headers = _chatgpt_headers(token)
        else:
            headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
                       "Authorization": f"Bearer {token}"}
        out: dict = {}
        yielded = False
        failure: BaseException
        try:
            if chatgpt:
                from agent_runtime import plan_pacing

                await _await_bounded(plan_pacing.attempt(plan_turn), deadline=deadline, transient_on_idle=False)
            async with contextlib.aclosing(_responses_sse(
                url, body, headers, deadline=deadline, label=label,
                http_error=http_error, stream_error=stream_error, out=out,
            )) as events:
                async for kind, delta in events:
                    if kind == "text":
                        yielded = True
                        yield delta
                    elif kind == "reasoning" and emit_thinking_heartbeat:
                        yield ""
            break
        except httpx.HTTPStatusError as error:
            if yielded:
                raise
            if chatgpt and not refreshed and error.response is not None and error.response.status_code == 401:
                refreshed = True
                token = await _refreshed_chatgpt_token(deadline, error)
                continue
            failure = error
        except (LLMStreamError, httpx.TransportError, LLMConnectionError) as error:
            if yielded:
                raise
            failure = error
        delay = _retry_delay_for(failure, attempt, deadline)
        if delay is None:
            raise failure
        log.warning(f"Retrying a streamed {label} reply before its first text", attempt=attempt + 1)
        await asyncio.sleep(delay)
        attempt += 1

    if chatgpt:
        _clear_chatgpt_limit()
    reply = _responses_to_chat(out["response"], model)
    message = reply.choices[0].message
    if not message.content and not getattr(message, "refusal", None):   # a refusal is logged as it is read
        log.warning(f"{label} reply had no text", model=model, status=out["response"].get("status"))
    if usage_out is not None:
        usage_out.update(_responses_usage(out["response"]))


def _anthropic_content_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    result: list[dict] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "image_url" and isinstance(block.get("image_url"), dict):
            url = block["image_url"].get("url", "")
            if url.startswith("data:") and ";base64," in url:
                header, data = url.split(",", 1)
                result.append({"type": "image", "source": {
                    "type": "base64", "media_type": header[5:].split(";", 1)[0], "data": data,
                }})
            else:
                result.append({"type": "image", "source": {"type": "url", "url": url}})
        else:
            result.append({"type": "text", "text": block.get("text", "")})
    return result


def _to_anthropic_request(model: str, messages: list[dict], kwargs: dict, *, direct: bool = False) -> dict:
    system = []
    converted: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            system.extend(_anthropic_content_blocks(message.get("content")))
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id", ""),
                "content": _anthropic_content_blocks(message.get("content")),
            }
            if converted and converted[-1]["role"] == "user" and all(
                part.get("type") == "tool_result" for part in converted[-1]["content"]
            ):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            state = message.get("_stimma_provider_state")
            if isinstance(state, dict) and state.get("kind") == "anthropic_message" and isinstance(state.get("content"), list):
                content = state["content"]
            else:
                content = _anthropic_content_blocks(message.get("content"))
                for call in message.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    try:
                        call_input = json.loads(fn.get("arguments") or "{}")
                    except (TypeError, ValueError):
                        call_input = {"_malformed_arguments": str(fn.get("arguments"))[:2000]}
                    content.append({
                        "type": "tool_use", "id": call.get("id", ""),
                        "name": fn.get("name", ""), "input": call_input,
                    })
            converted.append({"role": "assistant", "content": content})
        else:
            converted.append({"role": "user", "content": _anthropic_content_blocks(message.get("content"))})

    body: dict = {"model": model, "messages": converted, "max_tokens": kwargs.get("max_tokens") or 4096}
    if system:
        body["system"] = system
    if kwargs.get("tools"):
        body["tools"] = [{
            "name": tool["function"]["name"],
            "description": tool["function"].get("description", ""),
            "input_schema": tool["function"].get("parameters", {"type": "object", "properties": {}}),
        } for tool in kwargs["tools"]]
    extra = dict(kwargs.get("extra_body") or {})
    body.update(extra)
    if direct and _uses_thinking_binding(model):
        thinking = body.get("thinking") or kwargs.get("thinking") or {"type": "adaptive"}
        # Binding controls require adaptive thinking. Legacy budgeted and
        # between-tools settings cannot carry this field on these models.
        if thinking.get("type") in {"enabled", "between_tools"}:
            thinking = {"type": "adaptive"}
        # Disabled thinking has no signed blocks to bind.
        if thinking.get("type") == "adaptive":
            body["thinking"] = {
                **thinking,
                "block_binding": {
                    **thinking.get("block_binding", {}),
                    "prefix_mismatch_behavior": "drop_block",
                },
            }
    thinking_config = body.get("thinking")
    if isinstance(thinking_config, dict) and thinking_config.get("type") == "enabled":
        budget = int(thinking_config.get("budget_tokens") or 0)
        if budget > 0:
            body["max_tokens"] = max(int(body.get("max_tokens") or 0), budget + 256)
    if kwargs.get("temperature") is not None and "thinking" not in body:
        body["temperature"] = kwargs["temperature"]
    if direct and kwargs.get("cacheable"):
        # Own copies: replayed signed blocks belong to persisted history.
        body = deepcopy(body)
        body["cache_control"] = {"type": "ephemeral"}
        system = body.get("system") or []
        preferred = [body]
        if system:
            system[-1]["cache_control"] = {"type": "ephemeral"}
            preferred.append(system[-1])
        remaining = 4 - len(preferred)
        # Breakpoints live on tools, system blocks, and message content blocks.
        # Never walk tool inputs: a tool may itself accept a cache_control key.
        candidates = list(body.get("tools") or []) + list(system)
        for message in body.get("messages") or []:
            candidates.extend(message.get("content") or [])
        for block in candidates:
            if not isinstance(block, dict) or "cache_control" not in block:
                continue
            if any(block is preferred_block for preferred_block in preferred):
                continue
            if remaining:
                remaining -= 1
            else:
                block.pop("cache_control")
    return body


_THINKING_BINDING_MODELS = (
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1", "claude-fable-5-2",
)
_THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"


def _uses_thinking_binding(model: str) -> bool:
    return any(model == name or model.startswith(name + "-") for name in _THINKING_BINDING_MODELS)


def _anthropic_to_chat(data: dict, requested_model: str) -> _Obj:
    blocks = data.get("content") or []
    text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
    thinking = "\n".join(block.get("thinking", "") for block in blocks if block.get("type") == "thinking")
    calls = [block for block in blocks if block.get("type") == "tool_use"]
    message: dict = {
        "role": "assistant", "content": text or None,
        "_stimma_provider_state": {"kind": "anthropic_message", "content": blocks},
    }
    if thinking:
        message["reasoning_content"] = thinking
    if calls:
        message["tool_calls"] = [{
            "id": call.get("id", ""), "type": "function",
            "function": {"name": call.get("name", ""), "arguments": json.dumps(call.get("input") or {})},
        } for call in calls]
    usage = data.get("usage") or {}
    stop_reason = data.get("stop_reason")
    finish = {"tool_use": "tool_calls", "max_tokens": "length"}.get(stop_reason, "stop")
    return _Obj({
        "id": data.get("id", ""), "model": requested_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
        },
    })


async def _acompletion_anthropic(*, model, messages, api_key, api_base, **kwargs) -> _Obj:
    url = f"{api_base.rstrip('/')}/messages"
    direct = urlparse(api_base).hostname == "api.anthropic.com"
    body = _to_anthropic_request(model, messages, kwargs, direct=direct)
    headers = {
        "Content-Type": "application/json", "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    headers.update(kwargs.get("extra_headers") or {})
    if direct and _uses_thinking_binding(model) and (body.get("thinking") or {}).get("block_binding", {}).get("prefix_mismatch_behavior") == "drop_block":
        beta_key = next((key for key in headers if key.lower() == "anthropic-beta"), "anthropic-beta")
        betas = [value.strip() for value in headers.get(beta_key, "").split(",") if value.strip()]
        if _THINKING_BINDING_BETA not in betas:
            betas.append(_THINKING_BINDING_BETA)
        headers[beta_key] = ",".join(betas)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, read=600.0, connect=10.0)) as client:
        resp = await client.post(url, json=body, headers=headers)
    if resp.status_code >= 400:
        raise _provider_http_error(resp, provider="Anthropic")
    return _anthropic_to_chat(resp.json(), model)


_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504, 529}


def _retryable_response(response: httpx.Response) -> bool:
    if response.status_code not in _RETRYABLE_STATUS:
        return False
    # Cloud can wrap an upstream rejection in a 503. Inspect its original
    # status and detail as well as native provider error types/codes.
    try:
        detail = response.json()
    except ValueError:
        detail = response.text
    text = json.dumps(detail).lower()
    permanent = (
        "quota", "billing", "insufficient_quota", "insufficient_balance",
        "credit balance", "credits", "payment", "subscription", "entitlement",
        "content_filter", "content filter", "content policy", "safety", "permission",
    )
    if any(marker in text for marker in permanent):
        return False
    if isinstance(detail, dict):
        error = detail.get("error", detail)
        if isinstance(error, dict):
            status = error.get("upstream_status")
            if isinstance(status, int) and 400 <= status < 500 and status not in {408, 429}:
                return False
    return True


def _retry_delay(attempt: int, response: httpx.Response | None) -> float | None:
    delay = random.uniform(0.5, 1.0) * (2 ** attempt)
    if response is not None and (value := response.headers.get("Retry-After")):
        try:
            retry_after = float(value)
        except ValueError:
            try:
                retry_after = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                retry_after = 0
        if retry_after > 60:
            return None
        delay = max(delay, retry_after)
    return delay


def _retry_delay_for(error: BaseException, attempt: int, deadline: float | None) -> float | None:
    """Seconds to wait before sending a failed request again (``attempt`` counts from 0), or None
    when it isn't sent again: the failure is not transient, the third attempt failed, or the
    wait would pass ``deadline`` (monotonic)."""
    if attempt >= 2:
        return None
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        # The ChatGPT plan's "usage unavailable" is temporary by contract.
        temporary = getattr(error, "plan_code", None) in _CHATGPT_UNAVAILABLE_CODES
        # A 429 on the plan is its limit: asking again at once is what a plan's abuse checks watch for.
        plan_limit = (getattr(error, "chatgpt_plan_error", None) or ("",))[0] == "chatgpt_rate_limited"
        if plan_limit or not (temporary or _retryable_response(response)):
            return None
        delay = _retry_delay(attempt, response)
    elif isinstance(error, LLMStreamError):
        # A stream that failed server-side (overload) is resent whole:
        # nothing from the failed attempt was returned or acted on.
        if not getattr(error, "transient", False):
            return None
        delay = _retry_delay(attempt, None)
    elif isinstance(error, (httpx.TransportError, LLMConnectionError)):
        cause = error.__cause__ if isinstance(error, LLMConnectionError) else error
        # A read timeout may already have spent minutes generating output.
        # Retry connection setup failures and disconnected sockets only.
        if not isinstance(cause, (httpx.ConnectTimeout, httpx.NetworkError, httpx.RemoteProtocolError)):
            return None
        delay = _retry_delay(attempt, None)
    else:
        return None
    if delay is None or (deadline is not None and (time.monotonic() + delay) >= deadline):
        return None
    return delay


async def acompletion(**kwargs) -> _Obj:
    """Retry only transient request failures, before any tools can execute.

    Each attempt owns its response/stream buffers; no partial output escapes.
    Cancellation deliberately bypasses this loop, including during backoff.
    """
    # Keep a refreshed cloud token across transient retries, and refresh only
    # once for the whole request rather than once per attempt.
    kwargs["_auth_refresh_state"] = {}
    chatgpt_deadline = (
        time.monotonic() + _CHATGPT_STREAM_TOTAL_TIMEOUT
        if kwargs.get("provider_kind") == "chatgpt"
        else None
    )
    if chatgpt_deadline is not None:
        kwargs["_deadline"] = chatgpt_deadline
    for attempt in range(3):
        try:
            return await _acompletion_once(**kwargs)
        except (httpx.HTTPStatusError, LLMStreamError, httpx.TransportError, LLMConnectionError) as error:
            delay = _retry_delay_for(error, attempt, chatgpt_deadline)
            if delay is None:
                raise
            if isinstance(error, LLMStreamError):
                log.warning("Retrying after a transient stream failure", attempt=attempt + 1, reason=str(error)[:200])
        await asyncio.sleep(delay)


def _chat_completion_messages(messages: list[dict]) -> list[dict]:
    """Normalize adjacent user content for templates that require alternating roles.

    Work only on the outgoing Chat Completions payload; persisted history and
    native provider adapters keep their stable message prefixes.
    """
    converted = []
    for message in messages:
        clean = {key: value for key, value in message.items() if not key.startswith("_stimma_")}
        if clean.get("role") == "user" and converted and converted[-1].get("role") == "user":
            previous = converted[-1]
            first, second = previous.get("content"), clean.get("content")
            if isinstance(first, str) and isinstance(second, str):
                previous["content"] = first + "\n\n" + second
            else:
                def parts(content):
                    return content if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
                previous["content"] = parts(first) + parts(second)
        else:
            converted.append(clean)
    return converted


def _chat_request(*, model, messages, api_key=None, api_base=None, thinking=None, cacheable=False,
                  session_id=None, _auth_refresh_state=None, **kwargs) -> tuple[str, dict, dict, bool]:
    """The url, body, headers and whether it is Stimma Cloud for one OpenAI-compatible
    /chat/completions request (shared by the plain and the streamed call)."""
    body: dict = {
        "model": model,
        # Namespaced continuation state is for Stimma's adapters, never an
        # OpenAI-compatible provider wire field.
        "messages": _chat_completion_messages(messages),
    }

    # Merge extra_body keys into the top-level body (OpenAI-compatible endpoints
    # accept them as top-level keys)
    extra_body = kwargs.pop("extra_body", None)
    if thinking:
        if extra_body is None:
            extra_body = {}
        extra_body["thinking"] = thinking
    if extra_body:
        body.update(extra_body)

    # Standard OpenAI params
    for key in ("temperature", "tools", "tool_choice",
                "response_format", "stop", "top_p", "n", "seed"):
        if key in kwargs:
            body[key] = kwargs.pop(key)

    # Output-token cap naming varies by provider: OpenAI's newer models
    # require max_completion_tokens, most others (vLLM, OpenRouter,
    # Fireworks) use max_tokens, and Anthropic's OpenAI-compat endpoint
    # REJECTS requests that set both. Pick one by host.
    if "max_tokens" in kwargs:
        val = kwargs.pop("max_tokens")
        if "api.openai.com" in (api_base or ""):
            body["max_completion_tokens"] = val
        else:
            body["max_tokens"] = val

    # Claude 5 models reject `temperature` outright on the Anthropic
    # OpenAI-compat endpoint ("deprecated for this model").
    if "api.anthropic.com" in (api_base or ""):
        body.pop("temperature", None)

    # Build URL — base_url is like "http://host/v1"
    if not api_base:
        raise ValueError("No LLM endpoint configured (api_base is empty)")
    url = f"{api_base.rstrip('/')}/chat/completions"

    headers = {"Content-Type": "application/json"}
    if api_key and api_key != "dummy":
        headers["Authorization"] = f"Bearer {api_key}"
    if cacheable:
        headers["X-Stimma-Cacheable"] = "true"
    if session_id:
        headers["X-Stimma-Session"] = str(session_id)

    # Detect if this is a Stimma Cloud endpoint (for 401 retry logic)
    from privacy_lockdown import is_stimma_service_url
    is_stimma_cloud = is_stimma_service_url(api_base)
    auth_refresh_state = _auth_refresh_state if _auth_refresh_state is not None else {}
    if is_stimma_cloud and auth_refresh_state.get("token"):
        headers["Authorization"] = f"Bearer {auth_refresh_state['token']}"
    if is_stimma_cloud:
        from privacy_lockdown import raise_if_enabled
        raise_if_enabled("Stimma models")

    # Mechanical correlation IDs (chat/run/agent-context) for Stimma Cloud's
    # server-side request grouping, plus the Stimma User-Agent (the single
    # sanctioned install-id egress). Cloud only — never sent to BYOAI/custom
    # endpoints.
    if is_stimma_cloud:
        headers.update(correlation_headers())
        try:
            from cloud_runtime import with_cloud_access_headers
            headers = with_cloud_access_headers(headers)
        except Exception:
            pass
        try:
            from user_agent import user_agent
            headers["User-Agent"] = user_agent()
        except Exception:
            pass

    return url, body, headers, bool(is_stimma_cloud)


async def _acompletion_once(*, model, messages, api_key=None, api_base=None,
                       thinking=None, cacheable=False, session_id=None,
                       provider_kind=None, _auth_refresh_state=None,
                       _deadline=None, **kwargs) -> _Obj:
    """Make a raw HTTP POST to an OpenAI-compatible /chat/completions endpoint.

    Returns an _Obj with the same attribute shape as the openai SDK response:
    response.choices[0].message.content, .tool_calls, response.usage, etc.

    Args:
        cacheable: Signal that this request is part of a multi-turn conversation
            whose message prefix is stable across calls. Downstream providers
            (Stimma Cloud -> Anthropic/OpenAI) use this to enable prompt caching.
        session_id: Stable identifier for the conversation. Forwarded to Stimma
            Cloud as X-Stimma-Session so the proxy can pin routing for prefix
            caching (e.g. Cloudflare Workers AI's x-session-affinity).
    """
    if provider_kind == "openai":
        return await _acompletion_openai_responses(
            model=model, messages=messages, api_key=api_key, api_base=api_base,
            thinking=thinking, cacheable=cacheable, session_id=session_id, **kwargs,
        )
    if provider_kind == "chatgpt":
        return await _acompletion_chatgpt(
            model=model, messages=messages, api_key=api_key, api_base=api_base,
            thinking=thinking, cacheable=cacheable, session_id=session_id,
            _deadline=_deadline, **kwargs,
        )
    if provider_kind == "anthropic":
        return await _acompletion_anthropic(
            model=model, messages=messages, api_key=api_key, api_base=api_base,
            thinking=thinking, cacheable=cacheable, session_id=session_id, **kwargs,
        )

    url, body, headers, is_stimma_cloud = _chat_request(
        model=model, messages=messages, api_key=api_key, api_base=api_base, thinking=thinking,
        cacheable=cacheable, session_id=session_id, _auth_refresh_state=_auth_refresh_state, **kwargs,
    )
    auth_refresh_state = _auth_refresh_state if _auth_refresh_state is not None else {}

    dump_dir = _dump_dir_for(model, session_id)
    if dump_dir is not None:
        _dump_request(dump_dir, url, body, headers, cacheable, session_id)

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, read=600.0, connect=10.0)) as client:
            resp = await client.post(url, json=body, headers=headers)
            if dump_dir is not None:
                _dump_response(dump_dir, resp, label="response")

            # On 401 from Stimma Cloud, force-refresh Firebase token and retry once
            if resp.status_code == 401 and is_stimma_cloud and not auth_refresh_state.get("attempted"):
                auth_refresh_state["attempted"] = True
                log.warning("got 401 from stimma cloud, attempting token refresh and retry")
                try:
                    from firebase_auth import force_refresh_id_token
                    fresh_token = await force_refresh_id_token()
                    if fresh_token:
                        auth_refresh_state["token"] = fresh_token
                        headers["Authorization"] = f"Bearer {fresh_token}"
                        resp = await client.post(url, json=body, headers=headers)
                        if dump_dir is not None:
                            _dump_response(dump_dir, resp, label="response_retry")
                        if resp.status_code != 401:
                            log.info("retry after token refresh succeeded")
                        else:
                            log.error("retry after token refresh still got 401")
                except Exception as e:
                    log.error(f"token refresh retry failed: {e}")

            if resp.status_code >= 400:
                try:
                    error_body = resp.text
                except Exception:
                    error_body = "(could not read response body)"
                log.error(
                    "LLM API error",
                    status=resp.status_code,
                    response_chars=len(error_body or ""),
                )

                # Extract the upstream provider's message for whichever error
                # path we end up taking. Shapes we handle:
                #   {"error": {"message": "...", "type": "..."}}  — OpenAI / Stimma Cloud
                #   {"error": "..."}                              — LM Studio, llama.cpp
                #   {"detail": "..."}                             — FastAPI-style
                #   plain text                                    — anything else
                upstream_msg = ""
                err_data: dict = {}
                err_type = ""
                try:
                    err_json = resp.json()
                except ValueError:
                    err_json = None
                if isinstance(err_json, dict):
                    raw_err = err_json.get("error")
                    if isinstance(raw_err, dict):
                        err_data = raw_err
                        err_type = err_data.get("type", "") or ""
                        upstream_msg = err_data.get("message") or err_data.get("detail") or ""
                    elif isinstance(raw_err, str):
                        upstream_msg = raw_err
                    if not upstream_msg:
                        detail = err_json.get("detail") or err_json.get("message")
                        if isinstance(detail, str):
                            upstream_msg = detail
                if not upstream_msg:
                    upstream_msg = (error_body or "").strip()

                # Stimma Cloud passes upstream provider detail through alongside
                # the friendly summary so we can surface it in the disclosure UI.
                upstream_msg_passthrough = err_data.get("upstream_message") if isinstance(err_data, dict) else None
                upstream_meta_passthrough = err_data.get("upstream_metadata") if isinstance(err_data, dict) else None
                upstream_status_passthrough = err_data.get("upstream_status") if isinstance(err_data, dict) else None

                # Stimma Cloud structured errors (type-tagged).
                if resp.status_code == 429 and err_type == "quota_exceeded":
                    raise QuotaExceededError(
                        message=err_data.get("message", "Usage quota exceeded"),
                        session=err_data.get("session"),
                        weekly=err_data.get("weekly"),
                        upstream_message=upstream_msg_passthrough,
                        upstream_metadata=upstream_meta_passthrough,
                        upstream_status=upstream_status_passthrough,
                    )

                if err_type == "content_filtered":
                    raise ContentFilteredError(
                        err_data.get("message", "Your message was flagged by content guidelines. Try rephrasing your request."),
                        upstream_message=upstream_msg_passthrough,
                        upstream_metadata=upstream_meta_passthrough,
                        upstream_status=upstream_status_passthrough,
                    )

                if err_type in ("insufficient_balance", "subscription_error"):
                    raise EntitlementError(
                        err_data.get("message", "Your Stimma account has no credits."),
                        upstream_status=resp.status_code,
                    )

                # Keep the summary generic and attach only bounded, sanitized
                # diagnostics for tool failures and the UI Details disclosure.
                raise _provider_http_error(resp, provider="LLM")

            resp.raise_for_status()
            data = resp.json()
            msg = data.get('choices', [{}])[0].get('message', {})
            reasoning_fields = [k for k in ('reasoning_content', 'reasoning', 'thinking') if k in msg and msg[k]]
            if reasoning_fields:
                log.debug(f"LLM response has reasoning fields: {reasoning_fields}")

            # Extract Stimma Cloud quota headers if present and inject into response
            # so they flow through the normal usage pipeline to the frontend.
            quota_session = resp.headers.get("X-Stimma-Quota-Session")
            quota_weekly = resp.headers.get("X-Stimma-Quota-Weekly")
            if quota_session or quota_weekly:
                data["_stimma_quota"] = {}
                if quota_session:
                    data["_stimma_quota"]["session_percent"] = float(quota_session)
                if quota_weekly:
                    data["_stimma_quota"]["weekly_percent"] = float(quota_weekly)

            return _Obj(data)
    except httpx.RequestError as e:
        # Transport-level failure: we never got an HTTP response back (DNS,
        # refused connection, TLS, connect/read timeout, …). httpx's own
        # message ("All connection attempts failed") names neither the host
        # nor whether it was Stimma Cloud or a local endpoint, so wrap it with
        # the target so the chat "Details" disclosure tells the user exactly
        # what was unreachable. (HTTPStatusError is not a RequestError, so the
        # 4xx/5xx paths above pass through untouched.)
        target = "Stimma" if is_stimma_cloud else f"the LLM endpoint at {api_base}"
        reason = str(e).strip() or type(e).__name__
        log.error(f"LLM connection error reaching {url}: {type(e).__name__}: {reason}")
        raise LLMConnectionError(
            f"Couldn't connect to {target}: {reason}",
            endpoint=api_base,
            is_cloud=bool(is_stimma_cloud),
        ) from e


class StreamUnsupported(Exception):
    """This endpoint or provider can't stream a chat completion here: ask it for the whole reply."""


# (api_base, model) pairs that answered a streamed request without streaming, or refused one.
_NO_STREAM: set = set()


async def astream_chat(*, model, messages, api_key=None, api_base=None, thinking=None, cacheable=False,
                       session_id=None, provider_kind=None, emit_thinking_heartbeat=False,
                       usage_out: dict | None = None, plan_turn: dict | None = None, **kwargs):
    """Stream a chat reply: an async iterator of its text deltas (reasoning deltas are never
    yielded; when ``emit_thinking_heartbeat=True``, reasoning deltas yield an empty string ``""``
    so callers enforcing a first-token deadline know the model is actively thinking).
    OpenAI-compatible endpoints stream /chat/completions; an OpenAI API key (``openai``) and the
    ChatGPT plan (``chatgpt``) stream the Responses API (_astream_responses). Raises
    StreamUnsupported before any delta when this provider has no streamed chat path here
    (Anthropic), when the endpoint refused a streamed request, or when it answered without
    streaming; the caller asks for the whole reply instead. It sets no deadline of its own beyond
    the Responses stall guards: the caller enforces them (an open connection that sends nothing
    is not something an HTTP read timeout always ends). A stream that has yielded text is never
    replayed. ``usage_out``: filled with the reply's usage where the provider reports it.
    ``plan_turn``: the paced small call this stream is (plan_pacing.turn_of), on the ChatGPT plan."""
    if provider_kind in ("openai", "chatgpt"):
        async with contextlib.aclosing(_astream_responses(
            model=model, messages=messages, api_key=api_key, api_base=api_base, provider_kind=provider_kind,
            emit_thinking_heartbeat=emit_thinking_heartbeat, usage_out=usage_out, plan_turn=plan_turn,
            thinking=thinking, cacheable=cacheable, session_id=session_id, **kwargs,
        )) as stream:
            async for delta in stream:
                yield delta
        return
    if provider_kind == "anthropic" or (api_base, model) in _NO_STREAM:
        raise StreamUnsupported(provider_kind or "endpoint")
    url, body, headers, is_stimma_cloud = _chat_request(
        model=model, messages=messages, api_key=api_key, api_base=api_base, thinking=thinking,
        cacheable=cacheable, session_id=session_id, **kwargs,
    )
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    headers["Accept"] = "text/event-stream"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, read=600.0, connect=10.0)) as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                if resp.status_code == 401 and is_stimma_cloud:
                    raise StreamUnsupported("auth")   # the whole-reply path refreshes the token
                if resp.status_code in (400, 404, 405, 415, 422, 501):
                    await resp.aread()
                    _NO_STREAM.add((api_base, model))
                    log.info(f"streaming refused by {model} ({resp.status_code}); asking for whole replies")
                    raise StreamUnsupported(str(resp.status_code))
                if resp.status_code >= 400:
                    await resp.aread()
                    raise _provider_http_error(resp, provider="LLM")
                if "text/event-stream" not in (resp.headers.get("content-type") or ""):
                    _NO_STREAM.add((api_base, model))   # answered whole: take it, and ask whole next time
                    data = json.loads(await resp.aread() or b"{}")
                    msg = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
                    if msg.get("content"):
                        yield str(msg["content"])
                    return
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        ev = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev.get("error"):
                        raise LLMStreamError(str(ev["error"])[:300])
                    if usage_out is not None and isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
                        usage_out.update(ev["usage"])
                    for ch in (ev.get("choices") or []) if isinstance(ev, dict) else []:
                        delta = ch.get("delta") or {}
                        txt = delta.get("content")
                        if txt:
                            yield str(txt)
                        elif emit_thinking_heartbeat and any(
                            delta.get(k) for k in ("reasoning_content", "reasoning", "thinking")
                        ):
                            yield ""
    except httpx.RequestError as e:
        target = "Stimma" if is_stimma_cloud else f"the LLM endpoint at {api_base}"
        raise LLMConnectionError(f"Couldn't connect to {target}: {str(e).strip() or type(e).__name__}",
                                 endpoint=api_base, is_cloud=bool(is_stimma_cloud)) from e
