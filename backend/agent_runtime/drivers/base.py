"""What a driver gives the runtime: a session it can start, feed, interrupt and read events from."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple, Optional


class Capabilities(NamedTuple):
    steer: Literal["tool_boundary", "native", "step_boundary", "interrupt", "next_turn"]
    cancel_reaches_tools: bool
    parallel_tools: Literal["all", "read_only", "none"]
    truncate_tail: bool
    compaction_events: bool
    image_input: bool
    usage: Literal["tokens", "plan_windows", "context_only"]
    tools_via: Literal["mcp", "in_process"]


@dataclass(frozen=True)
class Subagent:
    """A subagent the vendor's own agent can hand work to (Claude Code's Agent tool)."""
    description: str
    prompt: str
    tool_names: tuple[str, ...]  # our tools, unqualified; nothing else
    max_turns: Optional[int] = None


@dataclass
class SessionSpec:
    program: str  # the harness program to run
    declared_env: dict[str, str]
    cwd: str
    system_prompt: str
    mcp_url: str
    mcp_token: str
    tool_names: list[str]  # our tools, unqualified
    model: Optional[str] = None
    effort: Optional[str] = None
    thinking: Optional[bool] = None
    resume: Optional[str] = None  # vendor session id
    resume_at: Optional[str] = None  # keep history up to this assistant message
    drop_turn: Optional[str] = None  # our uuid of the user turn to drop
    fork: bool = False
    persist: bool = True  # False: not kept (Claude: no session file; Antigravity: conversation removed at close)
    max_turns: Optional[int] = None
    stream_deltas: bool = False  # True: also emit incremental TextDelta events during a turn
    subagents: dict[str, Subagent] = field(default_factory=dict)  # name -> subagent


@dataclass
class TurnInput:
    uid: str
    text: str
    images: list[dict] = field(default_factory=list)  # {"media_type", "data" (base64)}
    opens_turn: bool = True  # turn-opening text we assembled (no @path expansion); steers are False


# -- events ---------------------------------------------------------------------


@dataclass(frozen=True)
class Started:
    session_id: str
    version: str
    tools: list[str]
    servers: list[dict]


@dataclass(frozen=True)
class Accepted:
    """The harness echoed one of our inputs back by its uuid."""
    uid: str


@dataclass(frozen=True)
class Text:
    text: str
    message_id: Optional[str]
    anchor: Optional[str]  # the vendor's id for this assistant message (truncate-tail)


@dataclass(frozen=True)
class TextDelta:
    """An incremental text chunk streamed during an assistant message."""
    text: str


@dataclass(frozen=True)
class ThinkingDelta:
    """An incremental reasoning chunk streamed during an assistant message (liveness heartbeat)."""
    text: str = ""


@dataclass(frozen=True)
class Reasoning:
    text: str


@dataclass(frozen=True)
class ToolUse:
    tool_use_id: str
    name: str


@dataclass(frozen=True)
class ToolResultCommitted:
    tool_use_id: str
    is_error: bool
    text: str


@dataclass(frozen=True)
class Compacting:
    """The harness started summarizing the conversation to free up its context window."""


@dataclass(frozen=True)
class Compacted:
    """The conversation was made smaller to fit the window (or that failed).

    ``trigger``: ``auto`` or ``manual`` (the harness summarized), ``trimmed``
    (Stimma's own loop left older messages out). Token counts when known.
    """
    trigger: str
    pre_tokens: Optional[int] = None
    post_tokens: Optional[int] = None
    failed: Optional[str] = None  # why it failed; None when it worked


@dataclass(frozen=True)
class RateLimit:
    status: str
    resets_at: Optional[int]
    kind: Optional[str]
    utilization: Optional[float]


@dataclass(frozen=True)
class TurnEnded:
    session_id: str
    subtype: str
    is_error: bool
    result: Optional[str]
    taken_in: Optional[list[str]]  # uuids of our inputs this turn took in, when the harness says
    usage: Optional[dict[str, Any]]
    model_usage: Optional[dict[str, Any]]
    api_error_status: Optional[int]
    terminal_reason: Optional[str]
    duration_ms: int = 0
    error: Optional[Any] = None  # an errors.TurnError, when the driver already knows what went wrong


DriverEvent = Any
