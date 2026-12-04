"""Recovery for models that slip, for the in-process driver.

Vendor harnesses keep their own recovery; models Stimma drives itself get
this layer, the same recovery Stimma's own loop has always applied:

- Tool calls written into the reply as ``<tool_call>{...}</tool_call>`` text
  (what some local servers return when their parser fails) become real calls
  when they name an offered tool and carry a JSON object. Markup that can't be
  read that way gets one nudge.
- Arguments sent as a JSON-encoded string are decoded; anything that still
  isn't an object reaches the tool path as an error result, never a crash.
- Calls cut off at the output limit are not run; the model is told to split
  the work.
- An empty reply (no message, no call) is asked again once with a nudge; a
  second empty reply ends the turn with a note. A reply cut off at the output
  limit, or one with tool-call markup that couldn't be read, gets one nudge
  after the run ends.

:class:`RepairModel` wraps the model; :func:`nudge_for` decides the one retry
after a run ends.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from typing import Any, Optional

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.wrapper import WrapperModel

CUT_OFF_KEY = "__stimma_cut_off__"
INVALID_ARGS_KEY = "__stimma_invalid_arguments__"

CUT_OFF_TEXT = ("This call was cut off at the output limit and was not run. "
                "Split the work into smaller steps, then try again.")

MARKUP_NUDGE = (
    "<system-reminder>\n"
    "Your last response contained tool-call markup as plain text. No tool was called. "
    "Use the available native tool-calling interface for the next action; "
    "do not write tool-call tags in your message.\n"
    "</system-reminder>"
)
TRUNCATED_NUDGE = (
    "<system-reminder>\n"
    "Your response reached the output limit before it finished. Continue from the "
    "current work with the next necessary action; do not repeat your planning.\n"
    "</system-reminder>"
)
EMPTY_NUDGE = (
    "<system-reminder>\n"
    "Your last turn produced no message and no tool call, so nothing was sent to the user. "
    "Reply with a message now, or make the appropriate tool call if there is work to do.\n"
    "</system-reminder>"
)
CONTINUATION_NUDGE = (
    "<system-reminder>\n"
    "Your last tool call reported unresolved work (the flow build is still broken). "
    "Continue with the tool call that fixes it — do not end on a narration-only message.\n"
    "</system-reminder>"
)
INCOMPLETE_TEXT = ("The model stopped responding before I could finish, so I've paused here. "
                   "Tell me to continue and I'll pick up from the work already done.")

_QUOTED_RE = re.compile(r"```.*?```|`[^`]*`", re.S)
_MARKUP_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.S)


def coerce_arguments(raw: Any) -> dict:
    """A call's arguments as an object: JSON text and JSON-encoded strings decoded."""
    value = raw
    for _ in range(2):
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else {}
            except ValueError:
                break
    if isinstance(value, dict):
        return value
    return {INVALID_ARGS_KEY: raw if isinstance(raw, str) else json.dumps(raw, default=str)}


def has_markup(text: str) -> bool:
    unquoted = _QUOTED_RE.sub("", text or "")
    return "<tool_call>" in unquoted and "</tool_call>" in unquoted


def parse_markup(text: str, offered: set[str]) -> tuple[str, list[ToolCallPart]]:
    """Tool calls written as text. Returns the text without them and the calls it could read.

    Only unquoted markup counts (examples inside Markdown code are left alone).
    When any block can't be read as a call to an offered tool, nothing is
    taken out, so the caller can nudge instead of running half a batch.
    """
    if not has_markup(text):
        return text, []
    quoted = [(m.start(), m.end()) for m in _QUOTED_RE.finditer(text)]

    def in_quote(pos: int) -> bool:
        return any(a <= pos < b for a, b in quoted)

    calls: list[ToolCallPart] = []
    spans = []
    for match in _MARKUP_RE.finditer(text):
        if in_quote(match.start()):
            continue
        try:
            body = json.loads(match.group(1).strip())
        except ValueError:
            return text, []
        if not isinstance(body, dict):
            return text, []
        name = body.get("name")
        args = body.get("arguments", body.get("parameters", {}))
        if not isinstance(name, str) or name not in offered:
            return text, []
        arguments = coerce_arguments(args)
        if INVALID_ARGS_KEY in arguments:
            return text, []
        calls.append(ToolCallPart(tool_name=name, args=arguments, tool_call_id=f"call_{uuid.uuid4().hex[:12]}"))
        spans.append((match.start(), match.end()))
    if not calls:
        return text, []
    pieces, last = [], 0
    for start, end in spans:
        pieces.append(text[last:start])
        last = end
    pieces.append(text[last:])
    return "".join(pieces).strip(), calls


def repair_response(response: ModelResponse, offered: set[str]) -> ModelResponse:
    """The reply with markup calls made real, arguments decoded, and cut-off calls marked."""
    truncated = response.finish_reason == "length"
    parts: list = []
    changed = False
    for part in response.parts:
        if isinstance(part, TextPart) and not truncated:
            text, calls = parse_markup(part.content, offered)
            if calls:
                changed = True
                if text:
                    parts.append(replace(part, content=text))
                parts.extend(calls)
                continue
        if isinstance(part, ToolCallPart):
            if truncated:
                # Its arguments are probably torn; it is never run.
                parts.append(replace(part, args={CUT_OFF_KEY: True}))
                changed = True
                continue
            args = coerce_arguments(part.args)
            if args != part.args:
                changed = True
            parts.append(replace(part, args=args))
            continue
        parts.append(part)
    if not changed:
        return replace(response, parts=parts)
    details = dict(response.provider_details or {})
    # The vendor's own copy of the reply no longer matches the calls we run.
    details.pop("provider_state", None)
    details["repaired"] = True
    return replace(response, parts=parts, provider_details=details)


def text_of(response: ModelResponse) -> str:
    return "".join(p.content for p in response.parts if isinstance(p, TextPart))


def calls_of(response: ModelResponse) -> list[ToolCallPart]:
    return [p for p in response.parts if isinstance(p, ToolCallPart)]


def nudge_for(response: Optional[ModelResponse], *, unfinished: bool = False) -> Optional[str]:
    """The one retry a reply that ended the run gets, or None when it's a real ending.

    ``unfinished``: a tool in the last step reported work still to do (a flow
    program that doesn't build), so a narration-only ending isn't one.
    """
    if response is None:
        return None
    text = text_of(response)
    if calls_of(response):
        return None
    if has_markup(text):
        return MARKUP_NUDGE
    if response.finish_reason == "length":
        return TRUNCATED_NUDGE
    if unfinished:
        return CONTINUATION_NUDGE
    return None


def is_empty(response: ModelResponse) -> bool:
    return not calls_of(response) and not text_of(response).strip() and response.finish_reason != "length"


class RepairModel(WrapperModel):
    """Wraps the model: every reply comes back with the repairs above applied.

    An empty reply is asked again once, with the nudge, from the same
    conversation (the empty reply itself is never part of it). A second empty
    reply becomes the note that the model stopped responding, so the turn ends
    with something the user can act on.
    """

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        offered = {tool.name for tool in model_request_parameters.function_tools}
        response = repair_response(
            await self.wrapped.request(messages, model_settings, model_request_parameters), offered)
        if not is_empty(response):
            return response
        nudged = [*messages, ModelRequest(parts=[UserPromptPart(content=EMPTY_NUDGE)])]
        retry = repair_response(await self.wrapped.request(nudged, model_settings, model_request_parameters), offered)
        usage = response.usage + retry.usage
        if not is_empty(retry):
            return replace(retry, usage=usage)
        thinking = [p for p in (*response.parts, *retry.parts) if isinstance(p, ThinkingPart)]
        return replace(retry, parts=[*thinking, TextPart(content=INCOMPLETE_TEXT)], usage=usage,
                       finish_reason="stop")
