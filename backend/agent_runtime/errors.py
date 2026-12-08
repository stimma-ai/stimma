"""Typed errors a runtime turn can end with, as chat error items.

The item shapes match Stimma's own loop (``error_type``, ``error_summary``,
``raw_error`` in metadata, a plain sentence as the message), so the chat UI
shows them the same way.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


@dataclass
class TurnError:
    error_type: str
    message: str
    raw: str = ""
    resets_at: Optional[str] = None
    extra: dict = field(default_factory=dict)  # error-specific fields the chat UI reads (quota windows)

    def metadata(self) -> dict:
        data = {**self.extra, "error_type": self.error_type, "error_summary": self.message, "raw_error": self.raw}
        if self.resets_at:
            data["resets_at"] = self.resets_at
        return data


def tools_not_connected(detail: str = "") -> TurnError:
    return TurnError("tools_not_connected",
                     "Stimma's tools didn't connect to Claude, so this turn didn't run. Try again; if it keeps "
                     "happening, check Claude in Settings > AI connections.", raw=detail)


def stalled(who: str, seconds: float) -> TurnError:
    """The harness went silent mid-turn (no reply, nothing running): the turn was ended."""
    return TurnError("harness_stalled", f"{who} stopped responding, so this turn was ended. Try again.",
                     raw=f"no activity for {int(seconds)} s")


def restart_interrupted() -> TurnError:
    """Stimma quit or crashed while this turn ran; the turn is gone."""
    return TurnError("restart_interrupted", "Stimma restarted before this turn finished. Try again.")


def empty_reply() -> TurnError:
    """The model ended its turn with no text and no call."""
    return TurnError("empty_reply", "The model ended its turn without replying. Try again.")


def call_stalled(tool_name: str, seconds: float) -> TurnError:
    """A call still running after its turn ended made no progress within its limit, so it was stopped."""
    return TurnError("call_stalled", f"A {tool_name} call was still running {int(seconds // 60)} minutes after "
                     "its turn ended, so it was stopped.", raw=f"{tool_name} running {int(seconds)} s after its turn")


def signed_out(detail: str = "") -> TurnError:
    return TurnError("signed_out", "Claude is signed out. Sign in again in Settings > AI connections.", raw=detail)


def not_installed() -> TurnError:
    return TurnError("llm_plan_not_ready", "Claude Code isn't installed. Set it up in Settings > AI connections.")


def _reset_text(resets_at: Optional[int]) -> tuple[Optional[str], str]:
    if not resets_at:
        return None, ""
    when = datetime.fromtimestamp(int(resets_at), tz=timezone.utc)
    return when.isoformat(), f" It resets at {when.astimezone().strftime('%-I:%M %p')}."


def plan_limit(resets_at: Optional[int], detail: str = "") -> TurnError:
    iso, text = _reset_text(resets_at)
    return TurnError("plan_limit", f"Claude plan limit reached.{text}", raw=detail, resets_at=iso)


_SIGNED_OUT_HINTS = ("invalid api key", "please run /login", "not logged in", "oauth token", "authentication_error",
                     "401")


def from_turn(result_text: Optional[str], api_status: Optional[int], subtype: str,
              rejected_limit: Optional[int] = None, limit_hit: bool = False) -> TurnError:
    text = (result_text or "").strip()
    lower = text.lower()
    if limit_hit or api_status == 429 or "usage limit" in lower or "rate limit" in lower:
        return plan_limit(rejected_limit, text)
    if api_status in (401, 403) or any(h in lower for h in _SIGNED_OUT_HINTS):
        return signed_out(text)
    if api_status in (500, 502, 503, 529) or "overloaded" in lower:
        return TurnError("llm_provider_unavailable", "Claude is busy right now. Try again in a moment.", raw=text)
    if subtype == "error_max_turns":
        return TurnError("max_turns", "This turn ran as long as it can. Tell me to continue and I'll pick up "
                         "from the work already done.", raw=text)
    return TurnError("harness_error", "Claude stopped with an error. Try again.", raw=text or subtype)


def add(session, chat_id: int, error: TurnError, *, source_item_id: Optional[int] = None):
    """The error card, added to the caller's transaction (the caller commits and broadcasts it)."""
    from database import ChatItem

    meta = error.metadata()
    if isinstance(source_item_id, int):
        meta["source_item_id"] = source_item_id
    item = ChatItem(chat_id=chat_id, item_type="error", message_text=error.message,
                    item_metadata=json.dumps(meta))
    session.add(item)
    return item


async def write(session, ws_manager, chat_id: int, error: TurnError, *, source_item_id: Optional[int] = None) -> None:
    item = add(session, chat_id, error, source_item_id=source_item_id)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": item.to_dict()})
