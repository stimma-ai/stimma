"""Conversations with a model that go on over several calls ("threads").

Some callers talk to the same model more than once about the same thing:
Fluent's writer adds variants to a pool turn after turn, and the tool screen's
assistant runs step by step. Every caller builds its messages the way an API takes them (the system
prompt, the turns so far, the new message) and sends them inside ``using(thread)``:

- With an API key, a local server, a ChatGPT plan or Stimma Cloud, the messages
  go as they are, every time. The thread holds nothing.
- On a Claude or Antigravity plan, the plan's own program keeps the
  conversation. The first call opens a session with the system prompt and one
  self-contained message; each later call resumes that session and sends only
  what is new (what follows the last assistant turn). Stimma never replays a
  conversation into a plan's session.

``continues(config)`` says whether the next call goes on in this conversation.
When it doesn't (no session yet, another connection or model, or the session ended), the caller
sends one self-contained message instead of its turns so far. A session that
can't be resumed raises ``ThreadLost``; the thread is then empty, and the
caller's next call opens a new one the same way.

A thread's session stays in the plan's store (Claude Code's config dir, agy's
store) until the thread ends (``end``): when its caller starts over or lets it
go; it is removed then. Threads still open when Stimma stops are removed at the
next start (``agent_runtime.small_calls``). Only conversations that go on over
many calls use a thread: Fluent's variant writer and the tool screen's assistant.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Iterator, Optional

VENDOR_KINDS = ("claude", "antigravity")

_current: contextvars.ContextVar[Optional["Thread"]] = contextvars.ContextVar("llm_thread", default=None)


def vendor_kind(config: Any) -> Optional[str]:
    """The plan whose program keeps conversations for ``config``, or None."""
    kind = getattr(config, "provider_kind", None)
    return kind if kind in VENDOR_KINDS else None


def model_of(config: Any) -> str:
    return str(getattr(config, "model", "") or "")


def connection_of(config: Any) -> str:
    """The connection ``config`` runs on (its provider id), or "" when it has none."""
    route = str(getattr(config, "model_route_id", "") or "")
    return route.split(":", 1)[0] if ":" in route else ""


@dataclass
class Thread:
    """One conversation: on a Claude or Antigravity plan, the session its program keeps."""

    kind: str = ""          # the plan that keeps it ("" while nothing is kept)
    connection: str = ""    # the connection it was opened on (a plan's provider id)
    model: str = ""         # the model it was opened with
    session_id: str = ""    # the plan's own session id
    store: str = ""         # where the session is kept: Claude Code's config dir, or agy's store (its json)
    turns: int = 0          # turns taken in this session

    @property
    def held(self) -> bool:
        return bool(self.session_id)

    def continues(self, config: Any, *, restart: bool = False) -> bool:
        """Whether the next call goes on in this conversation.

        With a message list (API keys, local servers, ChatGPT, Cloud) it always
        does: the caller's turns go along, compacted as the caller likes. On a
        plan it does while the session lives, on the same connection and model,
        and unless the caller would ``restart`` here (it has written enough to
        compact its log: a kept session isn't compacted, it starts again)."""
        kind = vendor_kind(config)
        if kind is None:
            return True
        return (self.held and not restart and self.kind == kind and self.connection == connection_of(config)
                and self.model == model_of(config))

    def opened(self, kind: str, model: str, session_id: str, store: str = "", connection: str = "") -> None:
        self.kind, self.model, self.session_id, self.store, self.turns = kind, model, session_id, store, 1
        self.connection = connection

    def to_dict(self) -> dict:
        return asdict(self) if self.held else {}

    @classmethod
    def of(cls, obj: Any) -> "Thread":
        if not isinstance(obj, dict) or not obj.get("session_id"):
            return cls()
        return cls(kind=str(obj.get("kind") or ""), connection=str(obj.get("connection") or ""),
                   model=str(obj.get("model") or ""),
                   session_id=str(obj.get("session_id") or ""), store=str(obj.get("store") or ""),
                   turns=int(obj.get("turns") or 0))

    def end(self) -> None:
        """Let the conversation go (its kept session is removed, in the background); empty after."""
        if self.held:
            from agent_runtime import small_calls

            small_calls.end_thread(dict(asdict(self)))
        self.kind, self.model, self.session_id, self.store, self.turns = "", "", "", "", 0
        self.connection = ""


class ThreadLost(Exception):
    """Mixin for the error a call raises when its thread's session couldn't be resumed (the thread is empty now)."""


@contextmanager
def using(thread: Optional[Thread]) -> Iterator[Optional[Thread]]:
    """Model calls made inside go on in ``thread`` (``llm.llm_completion`` reads it)."""
    token = _current.set(thread)
    try:
        yield thread
    finally:
        _current.reset(token)


def current() -> Optional[Thread]:
    return _current.get()


def end_data(state: Any) -> None:
    """End a thread stored as ``Thread.to_dict`` (a pool or a conversation going away)."""
    Thread.of(state).end()


__all__ = ["Thread", "ThreadLost", "VENDOR_KINDS", "connection_of", "current", "end_data", "model_of", "using",
           "vendor_kind"]
