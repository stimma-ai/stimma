"""Seeding a fresh harness session from the chat's own record.

Chat items are the record; a vendor session is a cache. When a session
can't be resumed (none yet for this history, the history was edited or
deleted, another model, account or profile), the new session's
first message carries the conversation so far as a typed transcript: roles
kept, deleted items left out, each tool call summarized with its settled
outcome and never replayed. Older history beyond the budget is summarized as
a count.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select

BUDGET_CHARS = 60_000
CALL_CHARS = 300
RESULT_CHARS = 500
HISTORY_TYPES = ("user_message", "assistant_message", "tool_call", "tool_result", "hitl_request", "hitl_response")


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


async def history(session, chat_id: int, *, before_id: Optional[int] = None) -> list:
    from database import ChatItem

    query = select(ChatItem).where(ChatItem.chat_id == chat_id, ChatItem.item_type.in_(HISTORY_TYPES))
    if before_id is not None:
        query = query.where(ChatItem.id < before_id)
    return list((await session.execute(query.order_by(ChatItem.id))).scalars().all())


def revision(items: list) -> str:
    """A digest of the history: any edit or deletion changes it."""
    h = hashlib.sha256()
    for item in items:
        h.update(f"{item.id}|{item.item_type}|{item.message_text or ''}|{item.tool_result or ''}|".encode())
    return h.hexdigest()[:24]


@dataclass(frozen=True)
class Seen:
    """What :func:`revision` reads of an item, kept as it was when a turn started."""

    id: int
    item_type: str
    message_text: Optional[str]
    tool_result: Optional[str]


def snapshot(items: list) -> list[Seen]:
    return [Seen(i.id, i.item_type, i.message_text, i.tool_result) for i in items]


def revision_after_turn(at_start: Optional[list], now: list) -> str:
    """The history's revision once a turn is over: what it was at the turn's start plus what came after.

    An item deleted or edited while the turn ran keeps its form from the turn's
    start here, so the next turn (which reads the history as it is) sees a
    different revision and starts the harness afresh instead of resuming a
    session that still holds the old item.
    """
    if at_start is None:
        return revision(now)
    last = max((i.id for i in at_start), default=0)
    return revision([*at_start, *(i for i in now if i.id > last)])


def _line(item, calls: dict[str, str]) -> Optional[str]:
    try:
        meta = json.loads(item.item_metadata or "{}") if isinstance(item.item_metadata, str) else (item.item_metadata or {})
    except (TypeError, ValueError):
        meta = {}
    if item.item_type == "user_message":
        if (meta.get("background_task") or {}).get("superseded"):
            return None  # a restart notice the next one replaced
        if meta.get("stop_event"):
            return "[The user stopped the turn here.]"
        if meta.get("agent_notice"):
            return item.message_text or ""
        if meta.get("agent_from"):
            return f"Agent in chat {meta['agent_from']}: {item.message_text or ''}".rstrip()
        return f"User: {item.message_text or ''}".rstrip()
    if item.item_type == "assistant_message":
        if not (item.message_text or "").strip():
            return None
        return f"Assistant: {item.message_text}"
    if item.item_type == "tool_call":
        calls[item.tool_call_id or ""] = item.tool_name or "tool"
        return f"[Assistant called {item.tool_name}({_clip(item.tool_args or '', CALL_CHARS)})]"
    if item.item_type == "tool_result":
        name = calls.get(item.tool_call_id or "", "tool")
        result = item.tool_result or ""
        if '"__view_image__"' in result:
            result = "(an image was shown; view it again if needed)"
        return f"[{name} result, already done, do not repeat: {_clip(result, RESULT_CHARS)}]"
    if item.item_type == "hitl_request":
        prompt = meta.get("prompt") or ""
        return f"[Asked the user: {_clip(prompt, CALL_CHARS)}]"
    if item.item_type == "hitl_response":
        if "answer" in meta:
            who = "The requesting agent" if meta.get("agent_from") else "The user"
            return f"[{who} answered: {_clip(str(meta.get('answer') or ''), CALL_CHARS)}]"
        if "approved" in meta:
            return f"[The user {'approved' if meta.get('approved') else 'declined'} the request.]"
    return None


def transcript(items: list) -> str:
    calls: dict[str, str] = {}
    lines = [line for item in items if (line := _line(item, calls))]
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > BUDGET_CHARS:
            break
        kept.append(line)
    kept.reverse()
    omitted = len(lines) - len(kept)
    head = f"({omitted} earlier messages are not shown.)\n" if omitted else ""
    return head + "\n".join(kept)


def seed_text(items: list) -> str:
    if not items:
        return ""
    return ("<conversation-so-far>\nThis chat already has history, from an earlier session. It is shown here "
            "as a record: tool calls in it are finished and must not be run again.\n"
            f"{transcript(items)}\n</conversation-so-far>")
