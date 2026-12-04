"""Shared contract for plan connections: Claude, ChatGPT and Antigravity.

Each plan connection is a module in this package that exposes one
``Provider`` instance as ``provider``. The routes in
``routes/ai_connections.py`` dispatch to them by kind.

HTTP shape (all under ``/api/ai/connections``):

* ``GET  /``                         -> ``{"headless": bool, "connections": {kind: Status}}``
* ``GET  /{kind}/models``            -> ``{"models": [Model]}``
* ``POST /{kind}/connect``           -> ``Session`` (installs if needed, then signs in)
* ``GET  /sessions/{id}``            -> ``Session``
* ``POST /sessions/{id}/input``      -> ``Session``; body ``{"text": str}`` (a pasted code or address)
* ``POST /sessions/{id}/cancel``     -> ``Session``
* ``WS   /sessions/{id}/terminal``   -> raw terminal bytes, both ways (headless Claude sign-in only)
* ``POST /{kind}/sign-out``          -> ``Status``

Tokens never appear in any response.
"""
from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Optional, Protocol

Kind = Literal["claude", "chatgpt", "antigravity"]
KINDS: tuple[Kind, ...] = ("claude", "chatgpt", "antigravity")

ConnectionState = Literal["connected", "signed_out", "not_installed", "error"]
ProgramSource = Literal["own", "desktop", "managed"]
SessionPhase = Literal["installing", "signing_in", "waiting_for_input", "done", "error", "cancelled"]


@dataclass
class Program:
    """The vendor program a connection runs (Claude Code, Antigravity CLI)."""

    name: str
    source: Optional[ProgramSource] = None  # None: not installed
    version: Optional[str] = None
    update_available: bool = False


@dataclass
class Limit:
    """A plan limit the user has hit."""

    resets_at: Optional[str] = None  # ISO 8601
    window: Optional[str] = None  # e.g. "5-hour", "weekly"


@dataclass
class Status:
    kind: Kind
    state: ConnectionState
    program: Optional[Program] = None  # None for ChatGPT, which runs in Stimma
    account: Optional[str] = None  # email or display name
    plan: Optional[str] = None  # "Pro", "Max", "Plus"...
    limit: Optional[Limit] = None
    error: Optional[str] = None  # user-facing, one sentence
    manage_usage_url: Optional[str] = None  # the plan's own usage page, where it has one (ChatGPT)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Model:
    """One model in a connection's live list, newest per series only."""

    id: str  # the id the provider expects, e.g. "claude-opus-5-5" or "opus"
    name: str  # display name, e.g. "Opus 5.5"
    series: str  # e.g. "opus", "sol", "neon"
    efforts: list[str] = field(default_factory=list)
    default_for: list[Literal["agent", "fast"]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SessionInput:
    """What the session is waiting for from the user."""

    kind: Literal["code", "url"]
    prompt: str  # user-facing, one sentence


@dataclass
class SessionError:
    code: str  # stable machine string the frontend may switch on
    message: str  # user-facing, one sentence


@dataclass
class Session:
    """One connect attempt: install (if needed), then sign in."""

    kind: Kind
    id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    phase: SessionPhase = "signing_in"
    progress: Optional[int] = None  # 0-100 while installing
    message: Optional[str] = None  # user-facing status line
    auth_url: Optional[str] = None  # the sign-in page; the frontend opens it on desktop
    input: Optional[SessionInput] = None  # set while phase == "waiting_for_input"
    terminal: bool = False  # True when sign-in runs in a terminal panel (headless Claude)
    error: Optional[SessionError] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Provider(Protocol):
    kind: Kind

    async def status(self) -> Status: ...

    async def list_models(self) -> list[Model]: ...

    async def connect(self, *, headless: bool) -> Session:
        """Start installing (if needed) and signing in. Returns at once; work continues in the background."""
        ...

    async def submit_input(self, session: Session, text: str) -> Session: ...

    async def cancel(self, session: Session) -> Session: ...

    async def sign_out(self) -> Status: ...
