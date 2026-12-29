"""Antigravity through the unmodified Antigravity CLI (``agy``), over the Agent Client Protocol.

agy runs as ``agy acp`` (JSON-RPC over stdio, one line per message) with an
environment built from the allowlist (``claude_launch.environment``) plus what
the Antigravity connection declares: its sign-in home (Stimma's own when
isolated, the user's own otherwise) and agy's own updates off. The working
directory is the chat's workspace. Stimma introduces itself as Stimma and
never reads agy's sign-in.

Every session runs on an agy folder of Stimma's own, never the user's: on the
user's own sign-in it is ``--gemini-dir`` pointing into Stimma's programs
folder, while HOME and the desktop session stay the user's so agy finds the
sign-in it keeps in the system keyring; isolated, it is the managed home. The
user's rules, skills, plugins, MCP servers and settings never reach a session.
Where there is no keyring agy keeps the sign-in as a file in the folder, so a
fresh folder is signed out: the chat shows a card that offers signing in to
Antigravity for Stimma (the connection's own sign-in, on the same folder).

A session gets:

- our MCP server only, over HTTP with the session's bearer token (the token
  travels in the ``session/new`` request on stdin, never on the command line),
  its tools loaded eagerly (``_meta.antigravity.eagerMcpServers``): since 1.5.26
  agy otherwise offers the model one proxy tool and has it read each tool's
  description from a file first, which left it guessing argument names;
- Stimma's system prompt through agy's ``_meta.antigravity.systemPrompt.append``
  extension (agy keeps its own prompt; ours is appended);
- the Agent model and its thinking level through the session's config options.

Only Stimma's tools may run, and agy's own file tools (``read_file``,
``write_file``, ``edit_file``, what its model is trained on) on the files
Stimma's own file tools reach (``agy_files``): the chat's workspace, never a
read-only tree, and reads of the tool descriptions agy saves for Stimma's
server. agy's other tools (shell, browser, web, subagents...) are kept out in
layers:

- before every launch the ask-first "Tool Permission" (``strict``) is saved
  into the settings.json agy reads for the session, in Stimma's own folder;
  agy's ``--settings`` doesn't reach ``agy acp``, so the saved setting is what
  counts;
- the session asks agy to leave its built-in tools out (``disableBuiltInTools``;
  agy 1.5.24 accepts the field but keeps the tools of its default agent);
- the session is put in agy's ``default`` mode at start and refused when agy
  won't stay there; in it agy asks before each of its own tools, whatever allow
  or deny rules are saved;
- every permission request that isn't for one of Stimma's tools, or for one of
  agy's file tools on an allowed file, is refused.
  agy ends the turn as soon as a call is refused, without the model seeing the
  refusal, so the driver carries the turn on with a short note that points the
  model at Stimma's own tools (at most ``MAX_REFUSAL_NOTES`` times a turn); a
  turn that still ends with nothing said ends with a card, never blank. Only
  agy's text or a Stimma tool it asks for counts as it going on after a
  refusal: the model's other calls in the same reply are reported as new
  ``tool_call``\ s that failed, which isn't;
- and when agy runs one of its own tools without asking anyway (a mode
  switch, a setting changed under it), the turn ends with an error card and the
  agy process is stopped at once. agy reports every call ``in_progress`` before it
  asks, and again while it closes a call Stimma refused, so that alone isn't a
  tool running: a call of agy's own runs when it completes, or reports
  progress again without Stimma having been asked about it.

Events: message chunks are joined into one reply per stretch of text, thought
chunks into reasoning, tool calls are reported, and the ``session/prompt``
answer ends the turn. Stop sends ``session/cancel``. A message sent during a
turn steers it natively only on agy versions whose steering the live check has
confirmed; otherwise it waits for the turn to end and goes out as the next one.
A steer counts as taken in only when agy answers that steer's own prompt with
``end_turn``.

``STIMMA_ACP_TRACE=1`` writes every ACP frame agy and Stimma exchange (header
values, keys named like secrets and image data left out) to
``<data dir>/Logs/acp-trace/``, one file per agy process; it is off by default.

Conversations live where agy keeps them (its store, inside Stimma's folder);
each session records its store, and a chat's deletion removes them there (a
removal that fails stays pending and is tried again). A session saved in the
user's own folder (from before) is never resumed: the chat starts a new
session in Stimma's folder, seeded from its transcript. A session that isn't
kept (a small call) has its conversation removed when it closes.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from core.logging import get_logger

from .. import errors
from ..mcp.tools import SERVER_NAME
from .base import (
    Accepted,
    Capabilities,
    Compacted,
    Reasoning,
    SessionSpec,
    Started,
    Text,
    TextDelta,
    ThinkingDelta,
    ToolResultCommitted,
    ToolUse,
    TurnEnded,
    TurnInput,
)
from .agy_files import FileScope, native_path, paths_of
from .claude import SessionLost, ToolsNotConnected

log = get_logger(__name__)

DRIVER = "antigravity"
PROTOCOL_VERSION = 1
# agy 1.5.1 serves every ACP client (not only allowlisted editors) and appends
# a client's system prompt; older versions can't run a Stimma chat. Before 1.5.28,
# every agy process that started re-ran any turn still in flight in the shared agy
# folder, including another live chat's (duplicate model calls on the user's plan).
MIN_VERSION = (1, 5, 28)
# Versions the live check (tests/harness/agy_live_probe.py) has passed on.
TESTED_VERSIONS: tuple[str, ...] = ("1.5.24",)
# Versions on which the live check saw a prompt sent mid-turn steer the running
# turn (not replace it). Elsewhere a steer waits and goes out as the next turn.
STEER_TESTED_VERSIONS: tuple[str, ...] = ("1.5.24", "1.5.26")
# agy's docs: required for HTTP MCP servers the client supplies.
ACP_ARGS = ("acp", "--process-per-session")
# agy 1.5's session/new (and resume, fork) field that leaves its own tools out of the session.
# agy 1.5.24 accepts it but keeps the tools of its default agent; sent so a version that
# honors it does.
DISABLE_BUILT_IN_TOOLS = True
# agy 1.5.26+ loads a client's MCP tools lazily unless asked (the model reads each one's description from a
# file first); Stimma's are loaded eagerly so the model sees their real names and arguments.
EAGER_MCP = True
# How many times a turn is carried on after agy ended it on a refused tool of its own.
MAX_REFUSAL_NOTES = 2
# The only mode a Stimma session runs in: agy asks before every tool call.
SAFE_MODE = "default"
# What Stimma saves into its own agy folder: agy's "Tool Permission" that asks before
# every one of its own tools, in every mode. agy reads it from settings.json only.
ASK_FIRST = {"toolPermission": "strict"}
_CONVERSATION_ID = re.compile(r"[A-Za-z0-9_-]{6,128}")
# Antigravity offers other vendors' models too; Stimma runs only Gemini through it.
GEMINI_MODEL = re.compile(r"gemini-[a-z0-9][a-z0-9.\-]*")
START_SECONDS = 60.0
AUTH_SECONDS = 20.0
MCP_ATTACH_SECONDS = 20.0
CANCEL_SECONDS = 10.0
# How long closing a session gives agy to take and answer the cancel of a turn still open (see
# AcpSession.close). agy answers in milliseconds; a backend shutdown closes every chat at once within a few
# seconds in all.
CLOSE_CANCEL_SECONDS = 1.0
# After resuming a conversation agy may have taken up on its own (cut off by a restart), the prompt waits
# until agy has sent nothing for this long since the cancel, but no longer than the limit.
RESUME_QUIET_SECONDS = 1.0
RESUME_QUIET_LIMIT_SECONDS = 8.0
REQUEST_SECONDS = 60.0
# Removing a conversation runs agy. A closing session waits up to REMOVE_SECONDS; the
# removals left over at startup or by a chat deletion run in the background, a few at a time.
REMOVE_SECONDS = 60.0
BACKGROUND_REMOVE_SECONDS = 15.0
BACKGROUND_REMOVALS = 2

CAPABILITIES = Capabilities(
    steer="next_turn", cancel_reaches_tools=True, parallel_tools="all", truncate_tail=False,
    compaction_events=False, image_input=True, usage="context_only", tools_via="mcp",
)
NATIVE_STEER = CAPABILITIES._replace(steer="native")

PLAN = "Antigravity"
SETTINGS = "Settings > AI connections"


# -- typed errors ---------------------------------------------------------------------


class AcpError(Exception):
    """A JSON-RPC error answer from agy."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class NotReady(Exception):
    """The session can't start; ``error`` is the card the chat shows."""

    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.message)
        self.error = error


def not_installed() -> errors.TurnError:
    return errors.TurnError("llm_plan_not_ready",
                            f"The Antigravity CLI isn't installed. Set it up in {SETTINGS}.")


def outdated(version: str) -> errors.TurnError:
    return errors.TurnError("harness_outdated",
                            f"This Antigravity CLI ({version or 'unknown version'}) is too old for Stimma. "
                            f"Update it in {SETTINGS}.", raw=version)


def signed_out(detail: str = "") -> errors.TurnError:
    return errors.TurnError("signed_out", f"Antigravity is signed out. Sign in again in {SETTINGS}.", raw=detail)


def not_signed_in_for_stimma(detail: str = "") -> errors.TurnError:
    """Stimma's own agy folder has no sign-in (no keyring to share the user's): sign in for Stimma."""
    return errors.TurnError("signed_out", f"Antigravity isn't signed in for Stimma yet. Sign in to Antigravity for "
                            f"Stimma in {SETTINGS}.", raw=detail)


def tools_not_connected(detail: str = "") -> errors.TurnError:
    return errors.TurnError("tools_not_connected",
                            "Stimma's tools didn't connect to Antigravity, so this turn didn't run. Try again; if it "
                            f"keeps happening, check Antigravity in {SETTINGS}.", raw=detail)


def model_unavailable(model: str, available: list[str]) -> errors.TurnError:
    return errors.TurnError("model_unavailable",
                            f"{model} isn't available on your Antigravity plan right now. Choose another model.",
                            raw=f"{model} not in {available}")


def not_gemini(model: Optional[str]) -> errors.TurnError:
    return errors.TurnError("model_unavailable",
                            f"{model or 'This model'} can't run on Antigravity in Stimma. Choose a Gemini model.",
                            raw=f"not a Gemini model: {model!r}")


def unsafe(detail: str = "") -> errors.TurnError:
    return errors.TurnError("harness_unsafe",
                            "Antigravity started one of its own tools, which Stimma doesn't allow, so this turn "
                            "was stopped. Try again.", raw=detail)


def unsafe_mode(mode: Optional[str], detail: str = "") -> errors.TurnError:
    return errors.TurnError("harness_unsafe",
                            "Antigravity wouldn't run this chat in its ask-first mode, so this turn didn't run. "
                            "Try again.", raw=f"mode {mode!r} {detail}".strip())


def clock_time(when: datetime) -> str:
    """``3:05 PM`` in local time, the same on every platform."""
    local = when.astimezone()
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def plan_limit(resets_at: Optional[datetime], detail: str = "") -> errors.TurnError:
    """The plan-limit card; a reset time that can't be shown is left out, never an error."""
    if resets_at is not None:
        try:
            return errors.TurnError("plan_limit", f"Antigravity plan limit reached. It resets at "
                                    f"{clock_time(resets_at)}.", raw=detail,
                                    resets_at=resets_at.astimezone(timezone.utc).isoformat())
        except (ValueError, OverflowError, OSError, TypeError):
            pass
    return errors.TurnError("plan_limit", "Antigravity plan limit reached.", raw=detail)


def harness_error(detail: str = "", message: str = "Antigravity stopped with an error. Try again.") -> errors.TurnError:
    return errors.TurnError("harness_error", message, raw=detail)


# How agy 1.5 reports a model request it gave up on (after its own retries): one message chunk of its own,
# "\n⚠ agent executor error: generating and executing: Error 503, Message: …, Status: UNAVAILABLE, …\n",
# and then an ordinary end of turn.
EXECUTOR_ERROR = "\n\u26a0 agent executor error: "
_EXECUTOR_ERROR = re.compile(r"\n\u26a0 agent executor error: generating and executing: "
                             r"(Error \d{3}, Message: .*, Status: [A-Z_]+, Details: .*)\n", re.S)
# agy reports an upstream API failure as the turn's text ("Error 429, Message: …,
# Status: RESOURCE_EXHAUSTED" or "RESOURCE_EXHAUSTED (code 429): …").
_API_ERROR = re.compile(r"Error (\d{3}), Message: (.+?), Status: ([A-Z_]+|\d{3}[^,\n]*)", re.S)
_STATUS_ERROR = re.compile(r"(?<![A-Z_])([A-Z_]{4,}) \(code (\d{3})\): ([^\n]+)")
_QUOTA = re.compile(r"\b(QUOTA_EXHAUSTED|RESOURCE_EXHAUSTED)\b")
_RESET_STAMP = re.compile(r"quotaResetTimeStamp\"?\s*:\s*\"?([0-9T:.\-+Z]+)")
_DURATION = r"((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)"
_RESET_DELAY = re.compile(r"(?:quotaResetDelay|retryDelay)\"?\s*:\s*\"?" + _DURATION)
_RESETS_IN = re.compile(r"\bResets in " + _DURATION)


def _duration(text: str) -> float:
    seconds = 0.0
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", text):
        seconds += float(amount) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return seconds


def reset_time(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """When a quota resets, as agy states it (a timestamp or a delay). None when it can't tell; never raises."""
    try:
        now = now or datetime.now(timezone.utc)
        stamp = _RESET_STAMP.search(text or "")
        if stamp:
            with suppress(ValueError):
                when = datetime.fromisoformat(stamp.group(1).replace("Z", "+00:00"))
                return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        delay = _RESET_DELAY.search(text or "") or _RESETS_IN.search(text or "")
        if delay:
            seconds = _duration(delay.group(1))
            if 0 < seconds < 366 * 86400:
                return now + timedelta(seconds=seconds)
    except (ValueError, OverflowError, TypeError):
        pass
    return None


def _structured_text(*parts: Any) -> str:
    """agy's structured error data (an answer's ``_meta``, an error's ``data``) as text to read fields from."""
    out = []
    for part in parts:
        if part in (None, "", {}, []):
            continue
        try:
            out.append(part if isinstance(part, str) else json.dumps(part, default=str))
        except (TypeError, ValueError):
            continue
    return "\n".join(out)


def api_error(text: str) -> Optional[tuple[int, str, str]]:
    """(http status, status name, message) when ``text`` is agy's rendering of an API failure."""
    found = _API_ERROR.search(text or "")
    if found:
        status = found.group(3)
        return int(found.group(1)), status, found.group(2).strip()
    found = _STATUS_ERROR.search(text or "")
    if found:
        return int(found.group(2)), found.group(1), found.group(3).strip()
    return None


def error_from_acp(error: "AcpError", *, replied: bool) -> errors.TurnError:
    """The card for a JSON-RPC error agy answered a prompt with (agy's error object, never reply text)."""
    if error.code == -32000:
        return signed_out(error.message)
    if error.code == -32002:
        return harness_error(error.message, "This chat's Antigravity session ended. Try again.")
    text = _structured_text(error.message, error.data)
    return error_from_text(text, replied=replied) or harness_error(text[:500])


def error_from_text(text: str, *, replied: bool) -> Optional[errors.TurnError]:
    """A typed error for agy's own rendering of an API failure (an error object's text), else None."""
    if not text or len(text) > 4000:
        return None
    found = api_error(text)
    if found is None:
        return None
    status, name, message = found
    if status == 429 or _QUOTA.search(text):
        return plan_limit(reset_time(text), text[:500])
    if status == 401 or name == "UNAUTHENTICATED":
        return signed_out(text[:500])
    if status == 404 and not replied:
        return errors.TurnError("model_unavailable", "This model isn't available on your Antigravity plan right now. "
                                "Choose another model.", raw=text[:500])
    if status >= 500:
        return errors.TurnError("llm_provider_unavailable", "Antigravity is busy right now. Try again in a moment.",
                                raw=text[:500])
    return harness_error(text[:500], message=f"Antigravity stopped: {message}")


def parse_version(version: Optional[str]) -> Optional[tuple[int, int, int]]:
    found = re.match(r"^(?:v|agy_acp_server_)?(\d+)\.(\d+)\.(\d+)", (version or "").strip())
    return (int(found.group(1)), int(found.group(2)), int(found.group(3))) if found else None


def appends_system_prompt(init: dict) -> bool:
    meta = ((init.get("agentCapabilities") or {}).get("_meta") or {}).get("antigravity") or {}
    return isinstance(meta.get("systemPrompt"), dict) and meta["systemPrompt"].get("append") is True


# -- where agy keeps a session's conversation ------------------------------------------


@dataclass(frozen=True)
class Store:
    """Where agy keeps a session's conversation (agy's "store").

    ``home`` is the HOME whose ``.gemini`` folder is the store, the way agy's
    ``conversations`` commands find it. ``gemini_dir`` goes to ``agy acp`` as
    ``--gemini-dir`` when the store isn't the launch HOME's own (Stimma's
    folder while agy signs in from the user's home and keyring). ``owned``: the
    folder is Stimma's, so Stimma's settings are saved in it (sessions recorded
    before Stimma had a folder of its own ran in the user's, which is never
    written to).
    """

    home: str
    gemini_dir: Optional[str] = None
    owned: bool = False

    @property
    def gemini(self) -> Path:
        return Path(self.gemini_dir) if self.gemini_dir else Path(self.home) / ".gemini"

    def launch_args(self) -> tuple[str, ...]:
        return ("--gemini-dir", self.gemini_dir) if self.gemini_dir else ()

    def key(self) -> str:
        """What resume binds to: the folder."""
        return str(self.gemini)

    def to_json(self) -> str:
        return json.dumps({"agy_store": asdict(self)})

    @classmethod
    def from_json(cls, raw: Optional[str]) -> Optional["Store"]:
        try:
            data = json.loads(raw or "null")
        except (TypeError, ValueError):
            return None
        if isinstance(data, list):  # how rows saved it at first: no store recorded
            return None
        found = data.get("agy_store") if isinstance(data, dict) else None
        if not isinstance(found, dict) or not isinstance(found.get("home"), str):
            return None
        return cls(home=found["home"], gemini_dir=found.get("gemini_dir"), owned=bool(found.get("owned")))


def settings_file(store: Store) -> Path:
    """The app data folder whose settings.json agy reads its "Tool Permission" from for a session in ``store``."""
    return store.gemini / "antigravity-cli"


def policy_settings() -> dict:
    """What Stimma saves into its own agy folder."""
    return dict(ASK_FIRST)


def save_policy(app_folder: Path) -> None:
    """Merge Stimma's settings into ``settings.json`` of an agy app data folder Stimma owns.

    Only ever called on Stimma's own folder; what else the file holds (agy's
    own keys) is kept as it is.
    """
    path = app_folder / "settings.json"
    current: Any = {}
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            current = {}
    if not isinstance(current, dict):
        current = {}
    merged = {**current, **policy_settings()}
    if merged == current:
        return
    app_folder.mkdir(parents=True, exist_ok=True)
    temp = app_folder / f".settings.json.{uuid.uuid4().hex}"
    temp.write_text(json.dumps(merged, indent=2))
    with suppress(OSError):
        temp.chmod(0o600)
    os.replace(temp, path)


def _inside(path: str, root: str) -> bool:
    try:
        full = os.path.realpath(path if os.path.isabs(path) else os.path.join(root, path))
        base = os.path.realpath(root)
        return os.path.commonpath([full, base]) == base
    except (ValueError, OSError):
        return False


# -- which tool a permission request is for ---------------------------------------------

_OUR_TITLE = re.compile(r"^Run mcp_" + re.escape(SERVER_NAME) + r"_(?P<tool>[A-Za-z0-9_]+)\??$")
_PROXIED_TITLE = re.compile(r"^MCP Tool (?P<tool>[A-Za-z0-9_]+)\??$")


def stimma_tool(tool_call: dict, ours: set[str]) -> Optional[str]:
    """The Stimma tool a permission request asks to run, or None for anything else agy has."""
    title = str(tool_call.get("title") or "").strip()
    raw = tool_call.get("rawInput")
    raw = raw if isinstance(raw, dict) else {}
    proxied = _PROXIED_TITLE.match(title)
    if proxied:
        tool = proxied.group("tool")
        if raw.get("ServerName") == SERVER_NAME and raw.get("ToolName") == tool and tool in ours:
            return tool
        return None
    if "CommandLine" in raw:
        return None
    named = _OUR_TITLE.match(title)
    if named and named.group("tool") in ours:
        return named.group("tool")
    if raw.get("ServerName") == SERVER_NAME and raw.get("ToolName") in ours:
        return str(raw["ToolName"])
    return None


def _option(options: list, kinds: tuple[str, ...]) -> Optional[str]:
    for kind in kinds:
        for option in options or []:
            if isinstance(option, dict) and option.get("kind") == kind and option.get("optionId"):
                return str(option["optionId"])
    return None


# -- JSON-RPC over the program's stdio -----------------------------------------------------


# Opt-in trace of every ACP frame, for diagnosing what agy sends in a live run (off unless set).
TRACE_ENV = "STIMMA_ACP_TRACE"
_SECRET_KEY = re.compile(r"authorization|token|secret|password|api[_-]?key|cookie", re.I)


def _redacted(value: Any, key: str = "") -> Any:
    """``value`` without secrets (header values, keys named like one) or image data."""
    if isinstance(value, dict):
        if key == "headers" or ("name" in value and "value" in value and _SECRET_KEY.search(str(value.get("name")))):
            return {k: ("[redacted]" if k == "value" else _redacted(v, k)) for k, v in value.items()}
        return {k: ("[redacted]" if _SECRET_KEY.search(str(k)) and isinstance(v, str) else _redacted(v, str(k)))
                for k, v in value.items()}
    if isinstance(value, list):
        if key == "headers":
            return [_redacted({**h, "value": "[redacted]"}, "") if isinstance(h, dict) else "[redacted]" for h in value]
        return [_redacted(v, key) for v in value]
    if isinstance(value, str) and key == "data" and len(value) > 200:
        return f"[{len(value)} chars]"
    return value


def trace_path() -> Optional[Path]:
    """Where this process traces ACP frames, when ``STIMMA_ACP_TRACE`` is set."""
    if os.environ.get(TRACE_ENV, "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    try:
        from log_tail import get_log_dir
        folder = get_log_dir() / "acp-trace"
    except Exception:  # noqa: BLE001 - no data dir: the system temp folder
        folder = Path(tempfile.gettempdir()) / "stimma-acp-trace"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.jsonl"


class _Rpc:
    def __init__(self, proc, on_notification: Callable[[str, dict], None],
                 on_request: Callable[[str, dict], Awaitable[Any]], on_exit: Callable[[], None]) -> None:
        self.proc = proc
        self._trace: Optional[Path] = None
        with suppress(Exception):
            self._trace = trace_path()
        self._next = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._on_notification = on_notification
        self._on_request = on_request
        self._on_exit = on_exit
        self._write_lock = asyncio.Lock()
        self._sending: set[asyncio.Task] = set()  # requests started but maybe not written yet
        self.closed = False
        self.stderr: list[str] = []
        self._tasks = {asyncio.create_task(self._read(), name="acp-read"),
                       asyncio.create_task(self._read_stderr(), name="acp-stderr")}

    async def _write(self, message: dict) -> None:
        if self.closed or self.proc.stdin is None:
            raise SessionLost("agy isn't running")
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        self.trace("out", message)
        async with self._write_lock:
            try:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise SessionLost("agy closed its input") from exc

    def trace(self, direction: str, message: dict) -> None:
        if self._trace is None:
            return
        try:
            with open(self._trace, "a", encoding="utf-8") as out:
                out.write(json.dumps({"t": round(time.time(), 3), "dir": direction, "msg": _redacted(message)}) + "\n")
        except Exception:  # noqa: BLE001 - tracing never breaks a session
            self._trace = None

    def start_request(self, method: str, params: dict) -> tuple[int, asyncio.Future]:
        self._next += 1
        request_id = self._next
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        task = asyncio.get_running_loop().create_task(self._send_request(request_id, method, params, future))
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)
        return request_id, future

    async def sent(self) -> None:
        """Until every request started so far has been written (a cancel must follow the prompt it cancels)."""
        if self._sending:
            await asyncio.gather(*list(self._sending), return_exceptions=True)

    async def _send_request(self, request_id: int, method: str, params: dict, future: asyncio.Future) -> None:
        try:
            await self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        except SessionLost as exc:
            self._pending.pop(request_id, None)
            if not future.done():
                future.set_exception(exc)

    async def request(self, method: str, params: dict, timeout: float = REQUEST_SECONDS) -> dict:
        _, future = self.start_request(method, params)
        return await asyncio.wait_for(future, timeout)

    async def notify(self, method: str, params: dict) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _answer(self, request_id: Any, method: str, params: dict) -> None:
        try:
            result = await self._on_request(method, params)
            reply = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except AcpError as exc:
            reply = {"jsonrpc": "2.0", "id": request_id, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:  # noqa: BLE001 - agy gets an error answer, never silence
            log.warning("ACP client request failed", method=method, error=type(exc).__name__)
            reply = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "internal error"}}
        with suppress(SessionLost):
            await self._write(reply)

    async def _read(self) -> None:
        stream = self.proc.stdout
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("{"):
                    continue  # agy prints the odd plain line (sign-in hints)
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                self.trace("in", message)
                method = message.get("method")
                if isinstance(method, str) and "id" in message:
                    asyncio.get_running_loop().create_task(
                        self._answer(message["id"], method, message.get("params") or {}))
                elif isinstance(method, str):
                    try:
                        self._on_notification(method, message.get("params") or {})
                    except Exception:  # noqa: BLE001
                        log.exception("ACP notification handling failed", method=method)
                elif "id" in message:
                    future = self._pending.pop(message["id"], None)
                    if future is None or future.done():
                        continue
                    if message.get("error"):
                        err = message["error"] if isinstance(message["error"], dict) else {}
                        future.set_exception(AcpError(int(err.get("code") or -32603), str(err.get("message") or ""),
                                                      err.get("data")))
                    else:
                        future.set_result(message.get("result") or {})
                    # Let the answer's callbacks run before the next line: what agy sent after an
                    # answer (the next turn's updates) must not be read as part of it.
                    await asyncio.sleep(0)
        except (asyncio.CancelledError, ValueError):
            pass
        finally:
            self.closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(SessionLost("agy ended"))
            self._pending.clear()
            self._on_exit()

    async def _read_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        with suppress(asyncio.CancelledError, ValueError):
            while True:
                line = await stream.readline()
                if not line:
                    return
                self.stderr.append(line.decode("utf-8", "replace").rstrip()[:500])
                del self.stderr[:-50]

    def stop_reading(self) -> None:
        for task in self._tasks:
            task.cancel()


# -- one agy session ----------------------------------------------------------------------


# Session updates that mean agy is working on the turn (not housekeeping such as its command list).
# usage_update's ``used`` falling below this share of the last report means agy compacted.
COMPACTED_BELOW = 0.9
_TURN_ACTIVITY = {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update", "usage_update",
                  "plan"}


class _Prompt:
    __slots__ = ("request_id", "uid", "opening", "note")

    def __init__(self, request_id: int, uid: str, opening: bool, note: bool = False) -> None:
        self.request_id = request_id
        self.uid = uid
        self.opening = opening
        self.note = note  # the driver's own note after a refusal, not something the user sent


def refusal_note(ours: set[str]) -> str:
    """What the model is told after Stimma refused one of agy's own tools (agy had ended the turn there)."""
    examples = [name for name in ("glob", "grep", "run_code") if name in ours]
    hint = f" (such as {', '.join(examples)})" if examples else ""
    return ("That tool call was declined automatically. It wasn't the user's choice: this app allows only the "
            "built-in read_file, write_file and edit_file, and only on files in your workspace (never .stimma/ or "
            f"another read-only folder). Use the tools of the \"{SERVER_NAME}\" MCP server for everything "
            f"else{hint}, and carry on with the user's request. If none of them can do it, say so.")


class PromptRejected(SessionLost):
    """agy refused the turn's prompt before doing anything with it: the turn failed (``error`` is its card)."""

    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.raw or error.message)
        self.error = error


class ProcessLost(SessionLost):
    """agy ended with a turn open: the turn failed (``error`` is its card) and goes on the actor's backoff."""

    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.raw or error.message)
        self.error = error


async def _await_uninterruptible(coro):
    """Run ``coro`` to completion even if canceled, then propagate any cancellation."""
    task = asyncio.ensure_future(coro)
    cancelled: Optional[asyncio.CancelledError] = None
    while True:
        try:
            result = await asyncio.shield(task)
            if cancelled is not None:
                raise cancelled
            return result
        except asyncio.CancelledError as exc:
            cancelled = exc
            if task.done():
                if not task.cancelled():
                    task.exception()
                raise


class AcpSession:
    """One chat's agy process and ACP session; the actor talks to it as it talks to any harness."""

    capabilities = CAPABILITIES

    def __init__(self, spec: SessionSpec, *, sign_in_guard: bool = False, extra_args: tuple[str, ...] = (),
                 store: Optional[Store] = None, profile_id: Optional[str] = None) -> None:
        self.spec = spec
        self.session_id: Optional[str] = None
        self.resumed = False
        self.forked = False
        self.version: Optional[str] = None
        self.init: dict = {}
        self.setup: dict = {}
        self.client: Optional[_Rpc] = None
        self.proc = None
        self.sign_in_guard = sign_in_guard
        self.auth_url_file: Optional[str] = None
        self.extra_args = extra_args
        self.launch_flags: tuple[str, ...] = ()  # what agy was started with after its program path
        home = spec.declared_env.get("HOME") or spec.declared_env.get("USERPROFILE") or str(Path.home())
        self.store = store or Store(home=home)
        self.ours = set(spec.tool_names)
        # Where agy's own file tools may work: what Stimma's file tools reach, and agy's saved descriptions
        # of Stimma's tools.
        self.files = FileScope(spec.cwd, profile_id, schema_dir=settings_file(self.store) / "mcp" / SERVER_NAME,
                               tools=self.ours)
        self.native_allowed: list[dict] = []  # agy's own file tool calls Stimma allowed (name, paths)
        self.denied: list[dict] = []  # built-in tool requests refused (title, kind, call id)
        self.allowed: list[str] = []  # Stimma tools agy asked to run
        self.mode: Optional[str] = None  # agy's session mode, as agy last reported it
        self.unsafe_event: Optional[dict] = None  # agy ran one of its own tools (or left the ask-first mode)
        self.account: Optional[str] = None  # the sign-in this process started as, when known
        self.forgotten: Optional[bool] = None  # a session not kept: its conversation removed at close
        self._scratch: Optional[Path] = None
        self._opening = False
        self._events: asyncio.Queue = asyncio.Queue()
        self._prompts: list[_Prompt] = []  # still unanswered, oldest first
        self._taken_in: list[str] = []
        self._outcome: Optional[tuple[str, Any]] = None  # ("stop", answer) or ("error", exception)
        self._updates = 0  # session updates seen this turn
        self._text = ""
        self._thought = ""
        self._replied = False
        self._turn_text: list[str] = []
        self._stderr: list[str] = []
        self._turn_open = False
        self._turn_started = 0.0
        self._last_update = 0.0  # when agy last sent this session an update
        self._cancel_requested = False
        self._closing_turn: Optional[asyncio.Event] = None  # set when agy answers the cancel sent at close
        self._context: Optional[int] = None
        self._window: Optional[int] = None
        self._usage: dict = {}
        self._tool_calls: dict[str, str] = {}  # ACP tool call id -> Stimma tool name
        self._calls: dict[str, dict] = {}  # ACP tool call id -> what agy said about it
        self._approved: set[str] = set()  # tool call ids Stimma allowed (its own tools)
        self._refused: set[str] = set()  # tool call ids of agy's own tools Stimma refused
        self._refused_since_prompt = 0  # refusals agy hasn't gone on from (yet), since the turn or its last note
        self._refused_in_turn = False  # Stimma refused one of agy's own tools this turn
        self._refusal_notes = 0  # notes sent this turn after agy ended it on a refusal
        self._closed = False
        self._closing: Optional[asyncio.Task] = None

    @property
    def steers_natively(self) -> bool:
        return bool(self.version) and self.version in STEER_TESTED_VERSIONS

    @property
    def tested(self) -> bool:
        return bool(self.version) and self.version in TESTED_VERSIONS

    @property
    def safe(self) -> bool:
        """Still in the ask-first mode, and nothing of agy's own has run."""
        return self.unsafe_event is None and self.mode in (None, SAFE_MODE)

    # -- lifecycle -----------------------------------------------------------------

    async def start(self) -> None:
        from ai_connections import claude_launch, programs

        if not GEMINI_MODEL.fullmatch(self.spec.model or ""):
            raise NotReady(not_gemini(self.spec.model))
        self._scratch = Path(tempfile.mkdtemp(prefix="stimma-agy-"))
        try:
            if self.store.owned:
                # Saved before every launch, where agy reads it for this session.
                save_policy(settings_file(self.store))
            env = claude_launch.environment(self.spec.declared_env)
            if self.sign_in_guard:
                # agy never opens a browser from a chat: a sign-in prompt is a signed-out card.
                self.auth_url_file = str(self._scratch / "sign-in.url")
                env = programs.without_browser(env, Path(self.auth_url_file))
            self.launch_flags = (*ACP_ARGS, *self.store.launch_args(), *self.extra_args)
            self.proc = await asyncio.create_subprocess_exec(
                self.spec.program, *self.launch_flags,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=env, cwd=self.spec.cwd, limit=16 * 1024 * 1024, **programs.new_group_kwargs(),
            )
        except BaseException:
            await self.close()
            raise
        self.client = _Rpc(self.proc, self._notification, self._client_request, self._exited)
        open_task = asyncio.create_task(self._open())
        try:
            await asyncio.wait_for(asyncio.shield(open_task), START_SECONDS)
        except BaseException:
            if not open_task.done():
                open_task.cancel()
                with suppress(BaseException):
                    await _await_uninterruptible(open_task)
            await _await_uninterruptible(self.close())
            raise
        _LIVE_SESSIONS.add(self.session_id or "")

    async def _open(self) -> None:
        from user_agent import get_app_version

        assert self.client is not None
        try:
            self.init = await self.client.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "stimma", "title": "Stimma", "version": get_app_version()},
            })
        except SessionLost as exc:
            raise NotReady(harness_error(self.stderr_tail(), "The Antigravity CLI didn't start. Try again.")) from exc
        self.version = str((self.init.get("agentInfo") or {}).get("version") or "") or None
        parsed = parse_version(self.version)
        if parsed is None or parsed < MIN_VERSION or not appends_system_prompt(self.init):
            raise NotReady(outdated(self.version or ""))
        self.capabilities = session_capabilities(self)
        self._opening = True
        try:
            on_key = uses_api_key(self.spec.declared_env)
            if on_key:
                await self._authenticate_with_key()
            try:
                await self._open_session()
            except AcpError as exc:
                if exc.code != -32000:
                    raise NotReady(harness_error(exc.message)) from exc
                if on_key:
                    # Never fall back to a sign-in when the connection declares a key.
                    raise NotReady(harness_error(exc.message, KEY_REFUSED)) from exc
                await self._authenticate(exc)
                try:
                    await self._open_session()
                except AcpError as again:
                    raise NotReady(self._signed_out(again.message) if again.code == -32000
                                   else harness_error(again.message))
            await self._ensure_mode()
            await self._choose_model()
        finally:
            self._opening = False
        if not self.safe:
            raise NotReady(unsafe_mode(self.mode) if self.unsafe_event is None
                           else unsafe(json.dumps(self.unsafe_event)))

    def _session_fields(self) -> dict:
        spec = self.spec
        # A session without Stimma's tools (a small call) gets no MCP server at all.
        servers = [{"type": "http", "name": SERVER_NAME, "url": spec.mcp_url,
                    "headers": [{"name": "Authorization", "value": f"Bearer {spec.mcp_token}"}]}] if spec.mcp_url else []
        meta: dict = {"systemPrompt": {"append": spec.system_prompt}}
        if servers and EAGER_MCP:
            meta["eagerMcpServers"] = [SERVER_NAME]
        fields = {"cwd": spec.cwd, "mcpServers": servers, "_meta": {"antigravity": meta}}
        if DISABLE_BUILT_IN_TOOLS:
            fields["disableBuiltInTools"] = True
        return fields

    async def _request_session(self, method: str, params: dict, *, forked: bool) -> dict:
        assert self.client is not None
        _, future = self.client.start_request(method, params)
        try:
            return await asyncio.wait_for(asyncio.shield(future), REQUEST_SECONDS)
        except asyncio.CancelledError:
            # If ACP already created or forked a conversation on disk, wait briefly for
            # its reply before tearing down so cleanup knows the sessionId to remove, even
            # if a second Stop cancels the startup task while recovery is in flight.
            async def _recover_reply() -> None:
                with suppress(Exception):
                    reply = await asyncio.wait_for(asyncio.shield(future), 2.0)
                    sid = str((reply or {}).get("sessionId") or "")
                    if sid and (not forked or sid != self.spec.resume):
                        self.session_id = sid
                        self.resumed = forked
                        self.forked = forked

            await _await_uninterruptible(_recover_reply())
            raise

    async def _open_session(self) -> None:
        assert self.client is not None
        caps = (self.init.get("agentCapabilities") or {}).get("sessionCapabilities") or {}
        if self.spec.resume and self.spec.fork and "fork" in caps:
            try:
                self.setup = await self._request_session(
                    "session/fork", {"sessionId": self.spec.resume, **self._session_fields()}, forked=True,
                )
                forked_id = str(self.setup.get("sessionId") or "")
                if forked_id and forked_id != self.spec.resume:
                    self.session_id, self.resumed, self.forked = forked_id, True, True
                    return
                log.info("agy session/fork returned no distinct session id; starting a new one")
            except AcpError as exc:
                if exc.code == -32000:
                    raise
                log.info("agy couldn't fork the session; starting a new one", code=exc.code)
        elif self.spec.resume and not self.spec.fork and "resume" in caps:
            try:
                self.setup = await self.client.request("session/resume", {"sessionId": self.spec.resume,
                                                                           **self._session_fields()})
                self.session_id, self.resumed = self.spec.resume, True
                # A conversation cut off mid-turn (Stimma restarted) is taken up again by agy on its own,
                # with a tool list frozen before Stimma's tools attached, and our prompt then collides
                # with it. One cancel first leaves agy idle, so the prompt opens a clean turn of its own.
                # agy ignores it when nothing is running. The prompt waits until agy has gone quiet: a
                # trajectory still winding down would otherwise stream into the turn the prompt opens.
                self._last_update = time.monotonic()
                await self.client.notify("session/cancel", {"sessionId": self.session_id})
                await self._quiet_after_resume()
                return
            except AcpError as exc:
                if exc.code == -32000:
                    raise
                log.info("agy couldn't resume the session; starting a new one", code=exc.code)
        self.setup = await self._request_session("session/new", self._session_fields(), forked=False)
        self.session_id, self.resumed, self.forked = str(self.setup.get("sessionId") or ""), False, False
        if not self.session_id:
            raise NotReady(harness_error("no session id", "The Antigravity CLI didn't start a session. Try again."))

    async def _quiet_after_resume(self) -> None:
        """Until agy sends nothing for :data:`RESUME_QUIET_SECONDS` (at most :data:`RESUME_QUIET_LIMIT_SECONDS`)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RESUME_QUIET_LIMIT_SECONDS
        while loop.time() < deadline:
            idle = time.monotonic() - self._last_update
            if idle >= RESUME_QUIET_SECONDS:
                return
            await asyncio.sleep(RESUME_QUIET_SECONDS - idle)
        log.info("agy kept sending updates after the resume's cancel; prompting anyway")

    async def _ensure_mode(self) -> None:
        """Put the session in agy's ask-first mode; refuse it when agy won't."""
        assert self.client is not None and self.session_id
        modes = self.setup.get("modes")
        if isinstance(modes, dict) and modes:
            current = modes.get("currentModeId")
            available = [str(m.get("id")) for m in modes.get("availableModes") or [] if isinstance(m, dict)]
            self.mode = str(current) if current is not None else None
            if self.mode != SAFE_MODE:
                if SAFE_MODE not in available:
                    raise NotReady(unsafe_mode(self.mode, f"offered {available}"))
                try:
                    await self.client.request("session/set_mode", {"sessionId": self.session_id,
                                                                   "modeId": SAFE_MODE})
                except AcpError as exc:
                    raise NotReady(unsafe_mode(self.mode, exc.message)) from exc
                self.mode = SAFE_MODE
        options = self.setup.get("configOptions") or []
        mode_option = next((o for o in options if isinstance(o, dict) and o.get("category") == "mode"), None)
        if mode_option is not None and mode_option.get("currentValue") != SAFE_MODE:
            if SAFE_MODE not in _option_values(mode_option):
                raise NotReady(unsafe_mode(str(mode_option.get("currentValue"))))
            if not await self._set_option(str(mode_option.get("id")), SAFE_MODE):
                raise NotReady(unsafe_mode(str(mode_option.get("currentValue")), "refused"))
            self.mode = SAFE_MODE

    async def _authenticate_with_key(self) -> None:
        """The connection declares a Gemini API key: agy runs on it, never on a sign-in.

        agy reads the key from its environment; GEMINI_API_KEY alone isn't
        enough, the session has to ask for that method.
        """
        assert self.client is not None
        try:
            await self.client.request("authenticate", {"methodId": API_KEY_METHOD}, timeout=AUTH_SECONDS)
        except (AcpError, asyncio.TimeoutError) as exc:
            raise NotReady(harness_error(getattr(exc, "message", "") or "timed out", KEY_REFUSED)) from exc

    async def _authenticate(self, first: AcpError) -> None:
        """agy asked for a sign-in: its own saved one is loaded this way, never a new one."""
        assert self.client is not None
        try:
            await self.client.request("authenticate", {"methodId": "oauth-personal"}, timeout=AUTH_SECONDS)
        except (AcpError, asyncio.TimeoutError) as exc:
            raise NotReady(self._signed_out(getattr(exc, "message", "") or first.message)) from exc
        if self._sign_in_prompted():
            raise NotReady(self._signed_out("agy wanted a new sign-in"))

    def _signed_out(self, detail: str) -> errors.TurnError:
        """Signed out at start: in Stimma's own folder, the card offers signing in to Antigravity for Stimma."""
        return not_signed_in_for_stimma(detail) if self.store.owned else signed_out(detail)

    def _sign_in_prompted(self) -> bool:
        if not self.auth_url_file:
            return False
        try:
            return bool(Path(self.auth_url_file).read_text().strip())
        except OSError:
            return False

    async def _choose_model(self) -> None:
        spec = self.spec
        assert self.client is not None and self.session_id
        options = self.setup.get("configOptions") or []
        model_option = next((o for o in options if isinstance(o, dict) and o.get("id") == "model"), None)
        models_block = self.setup.get("models") or {}
        if spec.model:
            if model_option is not None:
                values = _option_values(model_option)
                wanted = spec.model
                if wanted not in values:
                    # Older agy lists one id per thinking level ("<model>-high").
                    variants = [v for v in values if v.startswith(f"{wanted}-")]
                    if spec.thinking is False:
                        wanted = next(
                            (f"{wanted}-{lvl}" for lvl in _LOWEST_THOUGHT_LEVELS if f"{wanted}-{lvl}" in variants),
                            variants[0] if variants else "",
                        )
                    else:
                        wanted = f"{wanted}-{spec.effort}" if f"{wanted}-{spec.effort}" in variants else (
                            variants[0] if variants else "")
                if not wanted:
                    raise NotReady(model_unavailable(spec.model, values))
                if model_option.get("currentValue") != wanted:
                    if not await self._set_option("model", wanted):
                        raise NotReady(model_unavailable(wanted, []))
            elif models_block:
                ids = [str(m.get("modelId")) for m in models_block.get("availableModels") or [] if isinstance(m, dict)]
                if spec.model not in ids:
                    raise NotReady(model_unavailable(spec.model, ids))
                if models_block.get("currentModelId") != spec.model:
                    await self.client.request("session/set_model", {"sessionId": self.session_id,
                                                                    "modelId": spec.model})
        if spec.thinking is False or spec.effort:
            options = self.setup.get("configOptions") or options
            thought = next((o for o in options if isinstance(o, dict) and o.get("category") == "thought_level"), None)
            if thought is not None:
                value = _lowest_thought_level(thought) if spec.thinking is False else _match_effort(thought, spec.effort or "")
                if value and value != thought.get("currentValue"):
                    await self._set_option(str(thought.get("id")), value)
        # Whatever the saved connection says, the session runs a Gemini model or not at all.
        current = next((o.get("currentValue") for o in self.setup.get("configOptions") or []
                        if isinstance(o, dict) and o.get("id") == "model"), None)
        if current is not None and not GEMINI_MODEL.fullmatch(str(current)):
            raise NotReady(not_gemini(str(current)))

    async def _set_option(self, config_id: str, value: str) -> bool:
        assert self.client is not None
        try:
            result = await self.client.request("session/set_config_option", {
                "sessionId": self.session_id, "configId": config_id, "value": value})
        except AcpError as exc:
            log.info("agy refused a session option", option=config_id, code=exc.code)
            return False
        if isinstance(result, dict) and result.get("configOptions"):
            self.setup["configOptions"] = result["configOptions"]
        return True

    async def turn_check(self) -> None:
        if self.client is None or self.client.closed or self.proc is None or self.proc.returncode is not None:
            raise SessionLost("agy isn't running")
        if not self.safe:
            raise SessionLost("agy left the ask-first mode")

    @property
    def alive(self) -> bool:
        return (not self._closed and self.client is not None and not self.client.closed and self.proc is not None
                and self.proc.returncode is None)

    async def close(self) -> None:
        if self._closed:
            return
        cancel_first = self._turn_open and self.alive and not self.unsafe_event
        self._closed = True
        try:
            if cancel_first:
                await self._cancel_before_close()
        finally:
            # Torn down even when the caller gives up on the close.
            await _await_uninterruptible(self._teardown(cancelled_first=cancel_first))

    async def _teardown(self, *, cancelled_first: bool = False) -> None:
        from ai_connections import programs

        client, self.client = self.client, None
        proc = self.proc
        if client is not None:
            client.closed = True
            with suppress(Exception):
                if proc is not None and proc.stdin is not None:
                    proc.stdin.close()
        if proc is not None and proc.returncode is None:
            # Its turn already asked to stop, agy gets a shorter grace: the cancel and the grace together stay
            # within the few seconds the app gives the backend to quit.
            grace = 0.2 if self.unsafe_event else (0.5 if cancelled_first else 2)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), grace)
            programs.kill_tree(proc)
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
        if client is not None:
            self._stderr = list(client.stderr)
            client.stop_reading()
        self._lost()
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None
        if not self.spec.persist and self.session_id and self.session_id != self.spec.resume:
            self.forgotten = await forget_session(self.spec.program, self.store, self.session_id,
                                                  self.spec.declared_env, self.spec.cwd)
        _LIVE_SESSIONS.discard(self.session_id or "")

    async def _cancel_before_close(self) -> None:
        """Cancel the open turn and wait (briefly) for agy to answer it before the process goes.

        agy keeps a conversation whose process ended mid-turn as "interrupted by
        server restart", and its next start goes on with it by itself: a model
        call (one per worker) behind a turn Stimma already ended, and work no one
        watches. A conversation whose turn agy answered as cancelled is left
        alone. The answer doesn't end the turn here: the turn ends the way a
        close always ended it (``_lost``).
        """
        assert self.client is not None
        client = self.client
        answered = self._closing_turn = asyncio.Event()

        async def cancel() -> None:
            await client.sent()
            await client.notify("session/cancel", {"sessionId": self.session_id})
            await answered.wait()

        try:
            # One deadline for the writes and the answer: an agy that stopped reading can't hold the close.
            await asyncio.wait_for(cancel(), CLOSE_CANCEL_SECONDS)
        except (SessionLost, asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001 - closing goes on whatever agy does
            log.warning("cancelling agy's turn before closing it failed", exc_info=True)

    def stderr_tail(self) -> str:
        lines = self.client.stderr if self.client else getattr(self, "_stderr", [])
        return "\n".join(lines[-10:])

    def _lost(self) -> None:
        """The process ended (or was ended) with a turn open."""
        if not self._turn_open:
            return
        if self._cancel_requested:
            self._end_turn(subtype="interrupted", is_error=False)
            return
        # A failed turn, like a Claude Code that died: its untaken prompt waits on the backoff. Ended as an
        # ordinary turn, that prompt would go straight out again, to an agy that may die on it every time.
        self._turn_open = False
        self._prompts.clear()
        self._emit(ProcessLost(harness_error(self.stderr_tail(), "Antigravity stopped unexpectedly. Try again.")))

    def _exited(self) -> None:
        if not self._closed:
            self._lost()

    # -- what the actor calls ------------------------------------------------------------

    async def send(self, item: TurnInput) -> None:
        if not self.alive:
            raise SessionLost("agy isn't running")
        if item.opens_turn:
            if self._turn_open:
                raise RuntimeError("a turn is already running")
            if not self.safe:
                raise SessionLost("agy left the ask-first mode")
            self._turn_open = True
            self._turn_started = time.monotonic()
            self._cancel_requested = False
            self._taken_in = []
            self._turn_text = []
            self._outcome = None
            self._updates = 0
            self._replied = False
            self._usage = {}
            self._refused_since_prompt = 0
            self._refused_in_turn = False
            self._refusal_notes = 0
            self._executor_error: Optional[str] = None
            self._emit(Started(session_id=self.session_id or "", version=self.version or "",
                               tools=sorted(self.ours), servers=[{"name": SERVER_NAME}]))
            self._prompt(item, opening=True)
            return
        if not self._turn_open or not self.steers_natively:
            return  # not taken in: the actor sends it again as the next turn
        self._prompt(item, opening=False)

    def _prompt(self, item: TurnInput, *, opening: bool, note: bool = False) -> None:
        assert self.client is not None
        content: list[dict] = [{"type": "text", "text": item.text}]
        for image in item.images:
            content.append({"type": "image", "mimeType": image.get("media_type", "image/jpeg"), "data": image["data"]})
        sid = self.session_id
        if sid:
            _session_prompt_seq[sid] = _session_prompt_seq.get(sid, 0) + 1
            _session_prompt_inflight[sid] = _session_prompt_inflight.get(sid, 0) + 1
        request_id, future = self.client.start_request("session/prompt", {"sessionId": self.session_id,
                                                                           "prompt": content})
        self._prompts.append(_Prompt(request_id, item.uid, opening, note))

        def _finish(f, rid=request_id, prompt_sid=sid):
            if prompt_sid:
                remaining = _session_prompt_inflight.get(prompt_sid, 0) - 1
                if remaining <= 0:
                    _session_prompt_inflight.pop(prompt_sid, None)
                else:
                    _session_prompt_inflight[prompt_sid] = remaining
                _session_prompt_seq[prompt_sid] = _session_prompt_seq.get(prompt_sid, 0) + 1
            self._prompt_done(rid, f)

        future.add_done_callback(_finish)

    async def events(self) -> AsyncIterator:
        while True:
            event = await self._events.get()
            if isinstance(event, (PromptRejected, ProcessLost)):
                raise event
            yield event

    async def interrupt(self) -> None:
        if not self._turn_open or not self.alive:
            return
        self._cancel_requested = True
        with suppress(SessionLost):
            await self.client.sent()
            await self.client.notify("session/cancel", {"sessionId": self.session_id})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CANCEL_SECONDS
        while self._turn_open and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if self._turn_open:
            log.warning("agy didn't end the turn after a cancel; stopping it")
            await self.close()

    # -- what agy sends ---------------------------------------------------------------------

    def _emit(self, event) -> None:
        self._events.put_nowait(event)

    def _accept(self, uid: str) -> None:
        if uid not in self._taken_in:
            self._taken_in.append(uid)
            self._emit(Accepted(uid=uid))

    def _accept_opening(self) -> None:
        """agy is working on the turn: its opening prompt was taken in. Steers need their own answer."""
        opening = next((p for p in self._prompts if p.opening), None)
        if opening is not None:
            self._accept(opening.uid)

    def _flush_thought(self) -> None:
        if self._thought.strip():
            self._emit(Reasoning(text=self._thought.strip()))
        self._thought = ""

    def _flush_text(self) -> None:
        text, self._text = self._text, ""
        if not text.strip():
            return
        self._turn_text.append(text)
        self._replied = True
        self._emit(Text(text=text.strip(), message_id=None, anchor=None))

    def _notification(self, method: str, params: dict) -> None:
        if method != "session/update" or params.get("sessionId") != self.session_id:
            return
        self._last_update = time.monotonic()
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "current_mode_update":
            self._mode_changed(update.get("currentModeId"))
            return
        if kind == "config_option_update":
            mode = next((o.get("currentValue") for o in update.get("configOptions") or []
                         if isinstance(o, dict) and o.get("category") == "mode"), None)
            if mode is not None:
                self._mode_changed(mode)
            return
        if kind in ("tool_call", "tool_call_update") and self._ran_unasked(update):
            return
        if not self._turn_open:
            return  # replayed history, or agy's own housekeeping between turns
        if kind in _TURN_ACTIVITY:
            self._updates += 1
            self._accept_opening()
        if kind == "agent_message_chunk":
            self._flush_thought()
            chunk = _chunk_text(update.get("content"))
            failed = _EXECUTOR_ERROR.fullmatch(chunk)
            if failed:
                # agy's own notice that it gave up on the model, not a reply: the turn ends with its card.
                self._executor_error = failed.group(1)
                return
            if chunk.strip():
                self._refused_since_prompt = 0  # agy went on after the refusal
            self._text += chunk
            if self.spec.stream_deltas and chunk:
                self._emit(TextDelta(text=chunk))
        elif kind == "agent_thought_chunk":
            self._flush_text()
            chunk = _chunk_text(update.get("content"))
            self._thought += chunk
            if self.spec.stream_deltas and chunk:
                self._emit(ThinkingDelta())
        elif kind == "tool_call":
            self._flush_thought()
            self._flush_text()
            call_id = str(update.get("toolCallId") or "")
            title = str(update.get("title") or "")
            tool = stimma_tool(update, self.ours)
            if tool:
                self._tool_calls[call_id] = tool
            self._emit(ToolUse(tool_use_id=call_id, name=tool or title))
            if update.get("status") in ("completed", "failed"):
                self._tool_done(call_id, update)
        elif kind == "tool_call_update":
            if update.get("status") in ("completed", "failed"):
                self._tool_done(str(update.get("toolCallId") or ""), update)
        elif kind == "usage_update":
            before = self._context
            with suppress(TypeError, ValueError):
                self._context = int(update.get("used"))
            with suppress(TypeError, ValueError):
                self._window = int(update.get("size")) or self._window
            # agy says nothing over ACP when it compacts (its own /compact included): the only
            # sign is the conversation shrinking in a live session, which nothing else does.
            if before and self._context and self._context < before * COMPACTED_BELOW:
                self._emit(Compacted(trigger="auto", pre_tokens=before, post_tokens=self._context))

    # -- agy's own tools never run --------------------------------------------------------

    def _ran_unasked(self, update: dict) -> bool:
        """Note what agy says about a tool call; True when one of agy's own tools ran (the session is ended).

        agy reports every call ``in_progress`` first and only then asks for it, and reports a call Stimma
        refused ``in_progress`` once more before it fails; neither is the tool running. One of agy's own
        tools runs when it completes, or reports progress again without Stimma having been asked about it.
        """
        call_id = str(update.get("toolCallId") or "")
        first = call_id not in self._calls
        info = self._calls.setdefault(call_id, {"kind": None, "title": "", "rawInput": {}, "locations": []})
        for key in ("kind", "title", "name"):
            if update.get(key):
                info[key] = update[key]
        if isinstance(update.get("rawInput"), dict):
            info["rawInput"] = update["rawInput"]
        if isinstance(update.get("locations"), list):
            info["locations"] = update["locations"]
        status = update.get("status")
        if status not in ("in_progress", "completed") or self.unsafe_event is not None:
            return self.unsafe_event is not None
        if (call_id and call_id in self._approved) or stimma_tool({"title": info["title"], "rawInput": info["rawInput"]},
                                                     self.ours) is not None:
            return False
        if self._harmless(info):
            return False
        if status == "in_progress" and (first or call_id in self._refused):
            return False
        self._end_unsafe({"what": "tool", "kind": str(info.get("kind") or "other"),
                          "title": str(info.get("title") or "")[:200]})
        return True

    def _harmless(self, info: dict) -> bool:
        """agy's planning notes, and reads of the chat's workspace or of agy's saved descriptions of Stimma's tools.

        agy 1.5.27 on Windows read a saved description without asking.
        """
        kind = info.get("kind")
        if kind == "think":
            return True
        if kind in ("read", "search"):
            raw = info.get("rawInput") if isinstance(info.get("rawInput"), dict) else {}
            if "CommandLine" in raw:
                return False
            paths = [str(loc.get("path")) for loc in info.get("locations") or [] if isinstance(loc, dict)
                     and loc.get("path")]
            if isinstance(raw.get("Path"), str):
                paths.append(raw["Path"])
            return bool(paths) and all(_inside(native_path(p) or "", self.spec.cwd)
                                       or (kind == "read" and self.files.allows_path(p, write=False))
                                       for p in paths)
        return False

    def _mode_changed(self, mode: Any) -> None:
        self.mode = str(mode) if mode is not None else None
        if self.mode != SAFE_MODE and not self._opening and self.unsafe_event is None:
            self._end_unsafe({"what": "mode", "mode": self.mode})

    def _end_unsafe(self, event: dict) -> None:
        """agy ran something of its own: end the turn with a card and stop the process now."""
        self.unsafe_event = event
        log.warning("agy left Stimma's limits; ending its session", what=event.get("what"),
                    kind=event.get("kind") or event.get("mode"))
        if self._opening:
            return  # start refuses the session
        error = unsafe(json.dumps(event)) if event.get("what") == "tool" else unsafe_mode(event.get("mode"))
        self._flush_thought()
        self._flush_text()
        self._end_turn(subtype="error", is_error=True, error=error, result=None)
        with suppress(RuntimeError):
            self._closing = asyncio.get_running_loop().create_task(self.close())

    def _tool_done(self, call_id: str, update: dict) -> None:
        if call_id in self._tool_calls:
            self._emit(ToolResultCommitted(tool_use_id=call_id, is_error=update.get("status") == "failed",
                                           text=_content_text(update.get("content"))))

    async def _client_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            return self._permission(params)
        if method == "elicitation/create":
            return {"action": "decline"}
        raise AcpError(-32601, f"{method} isn't offered by Stimma")

    def _permission(self, params: dict) -> dict:
        """Allow Stimma's own tools; refuse everything else agy has built in. Never waits."""
        tool_call = params.get("toolCall") or {}
        options = params.get("options") or []
        tool = stimma_tool(tool_call, self.ours) if params.get("sessionId") == self.session_id else None
        if tool and self.unsafe_event is None:
            option = _option(options, ("allow_once",))
            if option:
                self.allowed.append(tool)
                self._refused_since_prompt = 0  # agy went on after any refusal: it's running a tool of ours
                if tool_call.get("toolCallId"):
                    self._approved.add(str(tool_call["toolCallId"]))
                return {"outcome": {"outcome": "selected", "optionId": option}}
        if (tool is None and self.unsafe_event is None and params.get("sessionId") == self.session_id
                and self._turn_open and not self._cancel_requested and not self._closed
                and self.files.allows(tool_call)):
            option = _option(options, ("allow_once",))
            if option:
                self.native_allowed.append({"name": str(tool_call.get("name") or ""),
                                            "paths": [str(p) for p in paths_of(tool_call)]})
                self._refused_since_prompt = 0  # agy goes on with its own file tool, inside Stimma's limits
                if tool_call.get("toolCallId"):
                    self._approved.add(str(tool_call["toolCallId"]))
                log.info("allowed one of agy's file tools", tool=str(tool_call.get("name") or ""))
                return {"outcome": {"outcome": "selected", "optionId": option}}
        self.denied.append({"title": str(tool_call.get("title") or "")[:200], "kind": tool_call.get("kind"),
                            "toolCallId": str(tool_call.get("toolCallId") or "")})
        if tool_call.get("toolCallId"):
            self._refused.add(str(tool_call["toolCallId"]))
        if self._turn_open:
            self._refused_since_prompt += 1
            self._refused_in_turn = True
        log.info("refused one of agy's built-in tools", kind=str(tool_call.get("kind") or "other"))
        option = _option(options, ("reject_once", "reject_always"))
        if option:
            return {"outcome": {"outcome": "selected", "optionId": option}}
        return {"outcome": {"outcome": "cancelled"}}

    # -- prompt answers ---------------------------------------------------------------------

    def _prompt_done(self, request_id: int, future: asyncio.Future) -> None:
        try:
            self._answered(request_id, future)
        except Exception as exc:  # noqa: BLE001 - an answer agy sent must never leave the turn open
            log.exception("handling agy's answer failed")
            self._end_turn(subtype="error", is_error=True,
                           error=harness_error(f"{type(exc).__name__}: {exc}", "Antigravity stopped with an error. "
                                               "Try again."))

    def _answered(self, request_id: int, future: asyncio.Future) -> None:
        index = next((i for i, p in enumerate(self._prompts) if p.request_id == request_id), None)
        if index is None or not self._turn_open:
            return
        prompt = self._prompts.pop(index)
        if future.cancelled():
            exc: Optional[BaseException] = SessionLost("cancelled")
        else:
            exc = future.exception()
        if exc is None:
            result = future.result() or {}
            stop = str(result.get("stopReason") or "end_turn")
            if not prompt.note and (stop == "end_turn" or (prompt.opening and stop != "cancelled")):
                # Its own answer says agy took it in (a steer counts only on end_turn).
                self._accept(prompt.uid)
            if not (not prompt.opening and stop == "cancelled" and not self._cancel_requested):
                self._outcome = ("stop", result)
            for key, value in _usage_of(result.get("usage")).items():
                self._usage[key] = self._usage.get(key, 0) + value
        elif prompt.opening or prompt.note or not isinstance(exc, AcpError):
            self._outcome = ("error", exc)
        else:
            log.info("agy refused a message sent during the turn; it goes out with the next one", code=exc.code)
        if self._prompts and not self._cancel_requested:
            if exc is None:
                # Another prompt carries the turn on: what was said so far came before it.
                self._flush_thought()
                self._flush_text()
            return
        if self._carry_on_after_refusal(exc):
            return
        self._flush_thought()
        if self._outcome and self._outcome[0] == "stop" and self._outcome[1].get("stopReason") == "refusal":
            # agy's quota notice is the card's text, not a reply (the stop reason says so).
            self._turn_text.append(self._text)
            self._text = ""
        self._flush_text()
        self._finish()

    def _carry_on_after_refusal(self, exc: Optional[BaseException]) -> bool:
        """agy ended the turn right after Stimma refused one of its tools: tell the model and carry on."""
        if (exc is not None or not self._refused_since_prompt or self._cancel_requested
                or getattr(self, "_executor_error", None)  # agy gave up on the model: the turn ends with its card
                or self.unsafe_event is not None or self._refusal_notes >= MAX_REFUSAL_NOTES or not self.alive
                or not self._outcome or self._outcome[0] != "stop"
                or str(self._outcome[1].get("stopReason") or "end_turn") != "end_turn"):
            return False
        self._refusal_notes += 1
        self._refused_since_prompt = 0
        log.info("agy ended the turn on a refused tool; carrying it on", note=self._refusal_notes)
        self._flush_thought()
        self._flush_text()
        try:
            self._prompt(TurnInput(uid=f"refusal-note-{uuid.uuid4().hex[:8]}", text=refusal_note(self.ours)),
                         opening=False, note=True)
        except Exception:  # noqa: BLE001 - the turn ends as it stands
            log.exception("couldn't carry the turn on after a refusal")
            return False
        return True

    def _finish(self) -> None:
        """Every prompt of the turn is answered: end it the way the last meaningful answer says."""
        if self._closing_turn is not None:
            self._closing_turn.set()  # the cancel sent at close is answered; close ends the turn
            return
        outcome = self._outcome or ("stop", {"stopReason": "end_turn"})
        text = "".join(self._turn_text)
        if outcome[0] == "error":
            exc = outcome[1]
            if self._cancel_requested:
                self._end_turn(subtype="interrupted", is_error=False)
            elif isinstance(exc, AcpError):
                error = error_from_acp(exc, replied=self._replied)
                if self._updates == 0 and not self._taken_in:
                    # Refused before agy did anything with it: a failed turn, not a reply.
                    self._turn_open = False
                    self._prompts.clear()
                    self._emit(PromptRejected(error))
                    return
                self._end_turn(subtype="error", is_error=True, error=error, result=exc.message[:500])
            else:
                self._lost()
            return
        result = outcome[1]
        stop = str(result.get("stopReason") or "end_turn")
        failed = getattr(self, "_executor_error", None)
        if failed and stop == "end_turn" and not self._cancel_requested:
            detail = failed
            self._end_turn(subtype="error", is_error=True, result=text[:500] or None,
                           error=error_from_text(detail, replied=bool(text.strip())) or harness_error(detail[:500]))
            return
        if stop == "cancelled":
            if self._cancel_requested:
                self._end_turn(subtype="interrupted", is_error=False)
            else:
                self._end_turn(subtype="error", is_error=True,
                               error=harness_error("cancelled", "Antigravity stopped this turn. Try again."))
        elif stop == "refusal":
            # agy turns a plan quota into this stop reason; the reset time is in its answer or its notice.
            structured = _structured_text(result.get("_meta"))
            self._end_turn(subtype="error", is_error=True, result=text[:500],
                           error=plan_limit(reset_time(structured) or reset_time(text), (structured or text)[:500]))
        elif stop == "max_turn_requests":
            self._end_turn(subtype="error_max_turns", is_error=True, result=text[:500])
        elif not text.strip() and self._refused_in_turn:
            # agy stopped on a refused tool of its own and never said anything: never a blank reply.
            self._end_turn(subtype="error", is_error=True, error=harness_error(
                "ended on a refused built-in tool", "Antigravity stopped after trying a tool Stimma doesn't allow. "
                "Try again."))
        else:
            self._end_turn(subtype="success", is_error=False, result=text[-500:] or None)

    def _end_turn(self, *, subtype: str, is_error: bool, error: Optional[errors.TurnError] = None,
                  result: Optional[str] = None) -> None:
        if not self._turn_open:
            return
        self._turn_open = False
        self._prompts.clear()
        usage = dict(self._usage)
        if self._context:
            usage["context_tokens"] = self._context
        if self._window:
            usage["context_window"] = self._window
        model = self.spec.model or ""
        self._emit(TurnEnded(
            session_id=self.session_id or "", subtype=subtype, is_error=is_error, result=result,
            taken_in=list(self._taken_in), usage=usage, model_usage={model: {}} if model else None,
            api_error_status=None, terminal_reason=None,
            duration_ms=int((time.monotonic() - self._turn_started) * 1000), error=error,
        ))


def _chunk_text(content: Any) -> str:
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    if isinstance(content, list):
        return "".join(_chunk_text(c) for c in content)
    return ""


def _content_text(content: Any) -> str:
    parts = []
    for block in content or []:
        if isinstance(block, dict):
            inner = block.get("content") if block.get("type") == "content" else block
            parts.append(_chunk_text(inner))
    return "\n".join(p for p in parts if p)[:2000]


def _option_values(option: dict) -> list[str]:
    values = []
    for entry in option.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if "value" in entry:
            values.append(str(entry["value"]))
        for inner in entry.get("options") or []:  # grouped options
            if isinstance(inner, dict) and "value" in inner:
                values.append(str(inner["value"]))
    return values


_EFFORT_NAMES = {"xhigh": ("xhigh", "extra", "extra high"), "max": ("max", "maximum")}
_LOWEST_THOUGHT_LEVELS = ("off", "none", "minimal", "low")


def _match_effort(option: dict, effort: str) -> Optional[str]:
    wanted = {effort.lower(), *_EFFORT_NAMES.get(effort.lower(), ())}
    for entry in option.get("options") or []:
        if not isinstance(entry, dict):
            continue
        value = str(entry.get("value") or "")
        name = str(entry.get("name") or "")
        if value.lower() in wanted or name.lower() in wanted:
            return value
    return None


def _lowest_thought_level(option: dict) -> Optional[str]:
    for level in _LOWEST_THOUGHT_LEVELS:
        matched = _match_effort(option, level)
        if matched:
            return matched
    values = _option_values(option)
    return values[0] if values else None


def _usage_of(usage: Any) -> dict:
    if not isinstance(usage, dict):
        return {}
    return {
        "input_tokens": int(usage.get("inputTokens") or 0),
        "output_tokens": int(usage.get("outputTokens") or 0),
        "cache_read_input_tokens": int(usage.get("cachedReadTokens") or 0),
        "cache_creation_input_tokens": int(usage.get("cachedWriteTokens") or 0),
        "reasoning_tokens": int(usage.get("thoughtTokens") or 0),
    }


def session_capabilities(session: AcpSession) -> Capabilities:
    return NATIVE_STEER if session.steers_natively else CAPABILITIES


# -- attaching a session to a chat's actor ---------------------------------------------------

# Sessions of agy processes running now (never removed under them).
_LIVE_SESSIONS: set[str] = set()


def chats_home() -> Path:
    """The HOME of Stimma's own agy folder on the user's own sign-in (the connection's, too)."""
    from ai_connections.antigravity import provider as agy

    return agy.stimma_home()


def chat_store() -> Store:
    """Where a new agy session (a chat's or a small call's) keeps its conversation: always Stimma's own folder.

    Isolated, that is the connection's managed home (its sign-in is a file in
    it). On the user's own sign-in it is :func:`chats_home`. Either way it comes
    from the connection, never from the launch's HOME (which a connection's
    extra variables may set), and goes to agy as ``--gemini-dir``, so the
    session, Stimma's saved settings and the connection's sign-in and status
    all use the same folder.
    """
    from ai_connections import programs
    from ai_connections.antigravity import provider as agy

    home = str(agy.managed.home if programs.isolated() else chats_home())
    return Store(home=home, gemini_dir=str(Path(home) / ".gemini"), owned=True)


API_KEY_METHOD = "gemini-api-key"
KEY_REFUSED = "Antigravity didn't accept the Gemini API key. Check it in Settings > AI connections."


def uses_api_key(declared: dict) -> bool:
    """Whether a session runs on a Gemini API key the connection declares instead of a sign-in."""
    return bool(declared.get("GEMINI_API_KEY"))


def session_identity(connection, located, declared: dict) -> Optional[str]:
    """Who a session runs as: the declared key (by a digest, so another key never resumes it), else the sign-in."""
    if uses_api_key(declared):
        import hashlib
        return "key-" + hashlib.sha256(declared["GEMINI_API_KEY"].encode()).hexdigest()[:16]
    return known_account(connection, located)


def known_account(connection, located) -> Optional[str]:
    """The sign-in the connection last reported for this agy, if it has one cached. Never asks agy."""
    cached = getattr(connection, "_status_cache", None)
    try:
        if cached and cached[1][0] == str(located.path) and getattr(cached[2], "signed_in", False):
            return getattr(cached[2], "account", None) or None
    except (IndexError, TypeError):
        pass
    return None


_PROCESS_EPOCH = uuid.uuid4().hex[:12]
_session_prompt_seq: dict[str, int] = {}
_session_prompt_inflight: dict[str, int] = {}


def session_prompt_marker(session_id: Optional[str]) -> tuple[str, bool]:
    """Return ``(epoch-scoped monotonic prompt marker, prompt currently in flight)`` for an ACP session."""
    seq = _session_prompt_seq.get(session_id, 0) if session_id else 0
    inflight = _session_prompt_inflight.get(session_id, 0) > 0 if session_id else False
    return f"{_PROCESS_EPOCH}:{seq}", inflight


async def attach(actor, db_session, chat, route, prior: list) -> bool:
    """Make sure the actor has a live agy session for this turn. True when it must be seeded."""
    from ai_connections.antigravity import provider as agy
    from config import get_settings
    from core.listener import port

    from .. import actor as actor_module
    from .. import seeding, sessions
    from ..mcp.endpoint import endpoint
    from ..mcp.grants import grants
    from ..mcp.tools import chat_tool_names
    from ..prompts import system_prompt
    from ..tool_calls import execution_workspace_dir, tool_scope

    if not GEMINI_MODEL.fullmatch(route.model_id or ""):
        raise actor_module._NotReady(not_gemini(route.model_id))
    located = await agy.locate()
    if located is None:
        raise actor_module._NotReady(not_installed())
    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    store = chat_store()
    # Resume only on the same profile, connection, agy folder and sign-in; an unknown sign-in never matches.
    # A declared API key is the identity: only the same key resumes its sessions.
    account = session_identity(agy, located, declared)
    bind = sessions.binding(actor.profile_id, route.provider_id,
                            f"{store.key()}|{account or 'unknown-' + uuid.uuid4().hex}")
    revision = seeding.revision(prior)
    row = await sessions.current(db_session, actor.chat_id, driver=DRIVER)
    workspace = str(execution_workspace_dir(chat))
    scope = tool_scope(chat)

    current = actor.session
    warm = (isinstance(current, AcpSession) and current.alive and current.safe and not actor.tools_lost
            and grants.is_live(actor.grant) and row is not None and row.id == actor.session_row_id
            and row.binding == bind and row.transcript_revision == revision and actor.route == route
            and current.spec.declared_env == declared and current.store.key() == store.key()
            and account is not None and current.account == account
            and current.spec.cwd == workspace)  # a chat moved to another project has a new workspace
    if warm:
        await current.turn_check()
        return False

    await actor.close()
    from .. import forks

    why = sessions.needs_fresh(row, bind=bind, revision=revision)
    resume = row.vendor_session_id if why is None and row is not None else None
    fork_mode = False
    pending_row = None
    expected_source_rev = None
    expected_prompt_marker = None
    if resume is None and row is None:
        pending_row = await forks.pending(db_session, actor.chat_id, driver=DRIVER)
        if pending_row is not None:
            source_rev = await forks.current_source_revision(db_session, pending_row)
            src = forks.ForkSource.from_json(pending_row.fork_source)
            cur_marker, cur_active = session_prompt_marker(src.source_session_id if src is not None else None)
            decision = forks.decide_pending(
                pending_row, driver=DRIVER, bind=bind, revision=revision,
                profile_id=actor.profile_id, store=store, source_current_revision=source_rev,
                source_current_prompt_marker=cur_marker, source_prompt_active=cur_active,
            )
            if decision.mode == "native_fork" and decision.source_session_id:
                resume = decision.source_session_id
                fork_mode = True
                if src is not None:
                    expected_source_rev = src.source_revision
                    expected_prompt_marker = src.source_prompt_marker

    from .. import scoped

    kind = scoped.kind_of(chat)
    sys_prompt = await system_prompt(db_session, chat)
    from ..chat_tasks import hidden
    tool_names = chat_tool_names(scope, hidden(chat), profile_id=actor.profile_id, chat_id=actor.chat_id)
    needs_mcp = kind is None or bool(tool_names)
    if getattr(chat, "scope_kind", None) is None:
        await actor_module._prepare_workspace(workspace, chat)

    async def _start_acp(resume_id: Optional[str], use_fork: bool):
        tok, gr = grants.issue_chat(
            profile_id=actor.profile_id, chat_id=actor.chat_id, workspace_dir=workspace,
            tool_scope=scope, generation=actor.generation, model_slug=route.model_slug, hidden=hidden(chat),
        )
        sp = SessionSpec(
            program=str(located.path), declared_env=declared, cwd=workspace,
            system_prompt=sys_prompt,
            mcp_url=f"http://127.0.0.1:{port()}/agent-mcp/" if needs_mcp else "",
            mcp_token=tok if needs_mcp else "",
            tool_names=tool_names,
            model=route.model_id, effort=route.effort,
            thinking=kind.thinking if kind is not None else None,
            resume=resume_id, fork=use_fork,
        )
        h = AcpSession(sp, sign_in_guard=True, store=store, profile_id=actor.profile_id)
        h.account = account
        async def _cleanup_start() -> None:
            unclaimed = h.session_id if (h.forked or not h.resumed) else None
            try:
                await h.close()
            finally:
                if unclaimed:
                    with suppress(Exception):
                        await forget_session(str(located.path), store, unclaimed, declared, cwd=workspace)
                grants.revoke_chat(actor.profile_id, actor.chat_id)

        try:
            await h.start()
            attached = (await _tools_attached(endpoint, gr.grant_id)) if needs_mcp else True
        except NotReady as exc:
            await _await_uninterruptible(_cleanup_start())
            raise actor_module._NotReady(exc.error) from None
        except (asyncio.TimeoutError, SessionLost, OSError) as exc:
            await _await_uninterruptible(_cleanup_start())
            raise actor_module._NotReady(harness_error(f"{type(exc).__name__}: {exc}",
                                                       "The Antigravity CLI didn't start. Try again.")) from None
        except BaseException:
            # Canceled while starting (Stop, or the chat deleted): nothing of it keeps running.
            await _await_uninterruptible(_cleanup_start())
            raise
        if not attached:
            await _await_uninterruptible(_cleanup_start())
            raise actor_module._NotReady(tools_not_connected("agy never listed Stimma's tools"))
        return h, gr

    harness, grant = await _start_acp(resume, fork_mode)
    try:
        if fork_mode and harness.forked and pending_row is not None:
            # Revalidate both the persisted source revision and ACP's epoch-scoped prompt
            # marker after the fork RPC: if the parent sent any prompt (including a silent
            # continuation with no visible ChatItem) while ACP was starting, discard the
            # forked session and seed from the branch's copied history instead.
            async with actor_module._db(actor.profile_id).async_session_maker() as fresh_db:
                latest_source_rev = await forks.current_source_revision(fresh_db, pending_row)
            latest_marker, latest_active = session_prompt_marker(resume)
            rev_changed = expected_source_rev is not None and latest_source_rev != expected_source_rev
            prompt_changed = latest_active or (
                expected_prompt_marker is not None and latest_marker != expected_prompt_marker
            )
            if rev_changed or prompt_changed:
                stale_id = harness.session_id
                log.info("acp fork source advanced during startup; discarding fork and seeding",
                         chat=actor.chat_id, forked_session=stale_id,
                         rev_changed=rev_changed, prompt_changed=prompt_changed)
                stale_harness = harness
                harness = None

                async def _discard_stale() -> None:
                    try:
                        await stale_harness.close()
                    finally:
                        if stale_id:
                            with suppress(Exception):
                                await forget_session(str(located.path), store, stale_id, declared, cwd=workspace)

                await _await_uninterruptible(_discard_stale())
                harness, grant = await _start_acp(None, False)
    except BaseException:
        async def _cleanup_attached() -> None:
            unclaimed = harness.session_id if (harness is not None and (harness.forked or not harness.resumed)) else None
            try:
                if harness is not None:
                    await harness.close()
            finally:
                if unclaimed:
                    with suppress(Exception):
                        await forget_session(str(located.path), store, unclaimed, declared, cwd=workspace)
                grants.revoke_chat(actor.profile_id, actor.chat_id)

        await _await_uninterruptible(_cleanup_attached())
        raise
    actor.session, actor.grant, actor.route, actor.tools_lost = harness, grant, route, False
    actor.context_digest = None
    from database import RuntimeSession

    await forks.expire_pending(db_session, actor.chat_id)
    if not harness.resumed or harness.forked:
        if row is not None:
            row.state = "stale"
        row = RuntimeSession(chat_id=actor.chat_id, driver=DRIVER, model=route.model_id, binding=bind,
                             persist=True, transcript_revision=revision, state="active")
        db_session.add(row)
    row.vendor_session_id = harness.session_id
    row.transcript_files = store.to_json()  # the store this session's conversation lives in
    row.model = route.model_id
    await db_session.commit()
    actor.session_row_id = row.id
    return not harness.resumed and bool(prior)


async def _tools_attached(endpoint, grant_id: str) -> bool:
    """Our endpoint saw agy's initialize and tools/list with this session's token."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + MCP_ATTACH_SECONDS
    while loop.time() < deadline:
        if {"initialize", "tools/list"} <= endpoint.attached(grant_id):
            return True
        await asyncio.sleep(0.1)
    return False


# -- removing agy's conversations --------------------------------------------------------------


async def forget_session(program: str, store: Store, session_id: str, declared: dict,
                         cwd: Optional[str] = None, timeout: float = REMOVE_SECONDS) -> bool:
    """Remove one session's conversation from the store it was made in. True when it's gone (or already was).

    Only ever in a store Stimma owns: Stimma runs nothing against the user's own
    agy folder, so a session recorded there is left alone (and counts as done).
    """
    import sys

    from ai_connections import claude_launch, programs

    if not store.owned:
        log.info("not removing a conversation outside Stimma's own agy folder")
        return True
    if not _CONVERSATION_ID.fullmatch(session_id or ""):
        log.warning("not removing an agy conversation with an unexpected id")
        return True
    # agy's conversations commands find the store through HOME.
    env_vars = {**declared, "HOME": store.home}
    if sys.platform == "win32":
        env_vars["USERPROFILE"] = store.home
    elif sys.platform.startswith("linux"):
        env_vars["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
    try:
        res = await programs.run([program, "conversations", "clean", "--yes", session_id],
                                 env=claude_launch.environment(env_vars), cwd=Path(cwd) if cwd else None,
                                 timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - tried again later
        log.warning("couldn't run agy to remove a conversation", error=type(exc).__name__)
        return False
    if res.code == 0:
        return True
    if f'"{session_id}" not found' in (res.stdout + res.stderr):
        return True  # nothing saved under that id (already removed)
    log.warning("agy couldn't remove a conversation", code=res.code, detail=(res.stderr or res.stdout)[-300:])
    return False


async def _mark_closed(profile_id: str, row_id: int) -> None:
    from database import RuntimeSession

    from .. import actor as actor_module

    try:
        async with actor_module._db(profile_id).async_session_maker() as session:
            row = await session.get(RuntimeSession, row_id)
            if row is not None and row.state != "closed":
                row.state = "closed"
                await session.commit()
    except Exception:  # noqa: BLE001 - the startup sweep tries again (the removal itself is idempotent)
        log.warning("couldn't record a removed agy conversation", exc_info=True)


async def _forget_rows(rows: list, *, timeout: float = REMOVE_SECONDS, concurrency: int = 1,
                       profile_id: Optional[str] = None) -> int:
    """Remove each row's conversation from its own store; a row is closed only once that worked.

    With ``profile_id`` each closed row is also committed at once, in a short
    transaction of its own (the rows are a detached snapshot); otherwise the
    caller's session commits them.
    """
    from ai_connections.antigravity import provider as agy
    from config import get_settings

    if not rows:
        return 0
    located = await agy.locate()
    if located is None:
        return 0  # tried again once agy is back
    provider = next((p for p in get_settings().llm_providers if p.kind == DRIVER and not p.deleted_at), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    limit = asyncio.Semaphore(max(1, concurrency))

    async def one(row) -> int:
        async with limit:
            if row.vendor_session_id in _LIVE_SESSIONS:
                return 0
            store = Store.from_json(row.transcript_files)
            # A session recorded without Stimma's own folder (the user's, or not recorded at all) is
            # only closed: Stimma never runs agy against the user's folder.
            if row.vendor_session_id and store is not None and store.owned:
                if not await forget_session(str(located.path), store, row.vendor_session_id, declared,
                                            str(agy.workdir()), timeout=timeout):
                    return 0
            row.state = "closed"
            if profile_id is not None:
                await _mark_closed(profile_id, row.id)
            return 1 if row.vendor_session_id and store is not None and store.owned else 0

    return sum(await asyncio.gather(*(one(row) for row in rows)))


async def remove_conversations(session, chat_id: int) -> int:
    """Chat deleted: every session the chat used is marked for removal, in the deletion's transaction.

    agy isn't run here (it would hold the deletion's write lock while it
    runs); once the deletion commits, :func:`remove_in_background` removes
    each conversation from its own store. A removal that fails leaves its
    row ``forgetting``, tried again at the chat runtime's next start and
    whenever a chat starts an agy session. Returns how many were marked.
    """
    from sqlalchemy import select

    from database import RuntimeSession

    rows = (await session.execute(select(RuntimeSession).where(
        RuntimeSession.chat_id == chat_id, RuntimeSession.driver == DRIVER,
        RuntimeSession.state != "closed"))).scalars().all()
    marked = 0
    for row in rows:
        if row.state == "pending_fork" or not row.vendor_session_id:
            row.state = "closed"
            row.fork_source = None
        else:
            row.state = "forgetting"
            marked += 1
    return marked


def _pending_query(chat_ids: Optional[list[int]] = None):
    from sqlalchemy import select

    from database import RuntimeSession

    query = select(RuntimeSession).where(RuntimeSession.driver == DRIVER, RuntimeSession.state == "forgetting")
    if chat_ids is not None:
        query = query.where(RuntimeSession.chat_id.in_(chat_ids))
    return query


async def retry_pending(session, chat_id: Optional[int] = None) -> int:
    """Try again the removals that didn't finish (deleted chats' sessions)."""
    rows = (await session.execute(_pending_query(None if chat_id is None else [chat_id]))).scalars().all()
    if not rows:
        return 0
    removed = await _forget_rows(list(rows))
    await session.commit()
    return removed


async def remove_in_background(profile_id: str, chat_ids: Optional[list[int]] = None) -> int:
    """The removals still pending (all of them, or these chats'), never in a transaction or on the serving path.

    The rows are read in a short transaction and detached; agy runs at most
    :data:`BACKGROUND_REMOVALS` at a time, each for at most
    :data:`BACKGROUND_REMOVE_SECONDS`, and each row is closed in its own
    short transaction once its removal worked. What fails stays pending.
    """
    from .. import actor as actor_module

    async with actor_module._db(profile_id).async_session_maker() as session:
        rows = list((await session.execute(_pending_query(chat_ids))).scalars().all())
        session.expunge_all()
    return await _forget_rows(rows, timeout=BACKGROUND_REMOVE_SECONDS, concurrency=BACKGROUND_REMOVALS,
                              profile_id=profile_id)


_background: set[asyncio.Task] = set()


def remove_later(profile_id: str, chat_ids: Optional[list[int]] = None) -> asyncio.Task:
    """:func:`remove_in_background` as a task of its own (after a chat deletion commits)."""
    async def run() -> None:
        try:
            await remove_in_background(profile_id, chat_ids)
        except Exception:  # noqa: BLE001 - tried again at the next start
            log.warning("removing agy conversations failed", exc_info=True)

    task = asyncio.create_task(run(), name="agy-conversation-removal")
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def sweep(profile_id: str) -> None:
    """After startup, in the background: removals that didn't finish.

    Startup never waits for it: serving and the generation workers start
    first, and live sessions are never touched.
    """
    try:
        await remove_in_background(profile_id)
    except Exception:  # noqa: BLE001 - tried again next time
        log.warning("retrying agy conversation removals failed", exc_info=True)
