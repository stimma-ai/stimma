"""Pacing for small calls on subscription plans (Claude, Antigravity, ChatGPT).

Fluent, Improve, titles, quick tasks and the rest can ask for dozens of model
calls in a few seconds. On a plan each one is a session of the vendor's own
program (Claude Code, the Antigravity CLI) or a request on the user's ChatGPT
sign-in, so a crowd of them at once looks nothing like one person working and
can trip a vendor's abuse detection. Every small call on a plan passes through
one limiter per plan, for the whole process (any thread, any event loop):

- at most ``CONCURRENCY`` run at once; the rest wait their turn;
- calls start at most ``STARTS_PER_MINUTE`` a minute, after a burst of
  ``START_BURST`` (each one may start a new program, so a fast run of short or
  failing calls never becomes a stream of program launches). On ChatGPT each
  request a call sends counts, retries included (``attempt``);
- calls a person is waiting on go ahead of background work (Fluent reading a
  prompt and writing its variants, Suggest);
- after the plan says its limit is reached, or that the user is signed out, new
  calls fail at once with that same error for a while (until the limit resets,
  at most ``HOLD_MAX`` seconds) instead of each asking the plan again.

Chat turns are not small calls and don't pass through here. Neither do delegated
tasks in a plan chat (a child session of the chat's own agent, like a chat turn),
but they don't start while a limit or sign-out holds (``check``), and their plan
errors are noted like a small call's.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from core.logging import get_logger

log = get_logger(__name__)

PLAN_KINDS = ("claude", "antigravity", "chatgpt")
CONCURRENCY = 5   # a coding agent running five subagents is ordinary use
STARTS_PER_MINUTE = 40.0
START_BURST = 5
HOLD_MAX = 300.0         # longest new calls fail at once after a plan limit
HOLD_NO_RESET = 60.0     # the same, when the plan gave no reset time
HOLD_SIGNED_OUT = 30.0
# Work nobody is waiting on: it waits behind everything else.
BACKGROUND_CONTEXTS = frozenset({"prompt-program"})


def paces(kind: Optional[str]) -> bool:
    return kind in PLAN_KINDS


@dataclass
class _Waiter:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future
    granted: bool = False
    gone: bool = False


@dataclass
class _Plan:
    lock: threading.Lock = field(default_factory=threading.Lock)
    running: int = 0
    now: deque = field(default_factory=deque)     # waiters someone is waiting on
    later: deque = field(default_factory=deque)   # background waiters
    tokens: float = field(default_factory=lambda: float(START_BURST))
    refilled: float = field(default_factory=time.monotonic)
    held_until: float = 0.0
    held: Optional[Callable[[], BaseException]] = None
    peak: int = 0
    starts: int = 0


_plans: dict[str, _Plan] = {}
_plans_lock = threading.Lock()
peak: dict[str, int] = {}  # most calls seen running at once, per plan (tests and probes)


def _plan(kind: str) -> _Plan:
    with _plans_lock:
        plan = _plans.get(kind)
        if plan is None:
            plan = _plans[kind] = _Plan()
        return plan


def reset() -> None:
    """Forget every plan's state (tests)."""
    with _plans_lock:
        _plans.clear()
    peak.clear()


def _background() -> bool:
    from llm_correlation import agent_context

    return agent_context() in BACKGROUND_CONTEXTS


def _check_hold(plan: _Plan) -> None:
    """Raise the plan's last limit or sign-in error while it holds."""
    if plan.held is not None and time.monotonic() < plan.held_until:
        exc = plan.held()
        try:
            exc._plan_pacing_held = True  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        raise exc


def check(kind: str) -> None:
    """Raise the plan's held error (a limit or a sign-out noted lately); nothing otherwise."""
    if paces(kind):
        plan = _plan(kind)
        with plan.lock:
            _check_hold(plan)


def _take_start(plan: _Plan) -> float:
    """Take one start from the plan's rate (under its lock); the seconds to wait before it."""
    now = time.monotonic()
    rate = STARTS_PER_MINUTE / 60.0
    plan.tokens = min(float(START_BURST), plan.tokens + (now - plan.refilled) * rate)
    plan.refilled = now
    pause = 0.0 if plan.tokens >= 1 else (1 - plan.tokens) / rate
    plan.tokens -= 1
    plan.starts += 1
    return pause


# The paced call running here: {"kind", "sent" (requests it has sent)}; see ``attempt``.
_turn: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("plan_turn", default=None)


def in_turn(kind: str) -> contextvars.Token:
    """Mark what runs from here as one paced call on ``kind`` (its requests count, see ``attempt``)."""
    return _turn.set({"kind": kind, "sent": 0})


def end_turn(token: contextvars.Token) -> None:
    _turn.reset(token)


def turn_of(kind: str) -> dict:
    """One paced call on ``kind`` to hand to ``attempt`` explicitly (a stream read across tasks)."""
    return {"kind": kind, "sent": 0}


async def attempt(turn: Optional[dict] = None) -> None:
    """Before each request a paced call sends: the first was counted when it got its turn; each
    retry (a refreshed sign-in, a transient failure, a malformed reply) takes a start of its own.
    ``turn``: the call's own (``turn_of``); else the one marked here (``in_turn``)."""
    turn = turn if turn is not None else _turn.get()
    if turn is None:
        return
    turn["sent"] += 1
    if turn["sent"] == 1:
        return
    plan = _plan(turn["kind"])
    with plan.lock:
        _check_hold(plan)
        pause = _take_start(plan)
    if pause > 0:
        await asyncio.sleep(pause)
        with plan.lock:
            _check_hold(plan)


async def acquire(kind: str, *, background: Optional[bool] = None) -> int:
    """Wait for this plan's turn; returns the milliseconds waited. Pair with ``release``.

    Raises the plan's held error (no call made) while a limit or sign-out holds."""
    plan = _plan(kind)
    began = time.monotonic()
    if background is None:
        background = _background()
    with plan.lock:
        _check_hold(plan)
        if plan.running < CONCURRENCY and not plan.now and not (plan.later and background):
            plan.running += 1
            waiter = None
        else:
            loop = asyncio.get_running_loop()
            waiter = _Waiter(loop, loop.create_future())
            (plan.later if background else plan.now).append(waiter)
    if waiter is not None:
        try:
            await waiter.future
        except BaseException:
            with plan.lock:
                handed = waiter.granted
                waiter.gone = True
            if handed:   # the turn was ours already: pass it on
                release(kind)
            raise
    try:
        with plan.lock:
            _check_hold(plan)   # a limit noted while this call waited
            plan.peak = max(plan.peak, plan.running)
            peak[kind] = max(peak.get(kind, 0), plan.running)
            pause = _take_start(plan)
        if pause > 0:
            await asyncio.sleep(pause)
            with plan.lock:
                _check_hold(plan)   # a limit noted while this call waited to start
    except BaseException:
        release(kind)
        raise
    return int((time.monotonic() - began) * 1000)


def release(kind: str) -> None:
    """End a turn: the next waiter (someone waiting first, then background work) gets it."""
    plan = _plan(kind)
    with plan.lock:
        for queue in (plan.now, plan.later):
            while queue:
                waiter = queue.popleft()
                if waiter.gone:
                    continue
                try:
                    waiter.loop.call_soon_threadsafe(_wake, waiter.future)
                except RuntimeError:   # its loop is closed: that caller is gone
                    waiter.gone = True
                    continue
                waiter.granted = True
                return
        plan.running = max(0, plan.running - 1)


def _wake(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


def running(kind: str) -> int:
    return _plan(kind).running


# ---------------------------------------------------------------------------
# Holding after a limit or a sign-out
# ---------------------------------------------------------------------------


def _seconds_until(resets_at: Any) -> Optional[float]:
    if resets_at in (None, ""):
        return None
    try:
        if isinstance(resets_at, (int, float)):
            when = float(resets_at)
        else:
            when = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None
    return when - datetime.now(timezone.utc).timestamp()


def _hold(kind: str, seconds: float, error: Callable[[], BaseException], why: str) -> None:
    seconds = max(1.0, min(HOLD_MAX, seconds))
    plan = _plan(kind)
    until = time.monotonic() + seconds
    with plan.lock:
        if plan.held is not None and plan.held_until >= until:
            return   # a longer hold (a known reset further away) stands
        plan.held_until = until
        plan.held = error
    log.info("plan small calls held", kind=kind, why=why, seconds=int(seconds))


def note(kind: str, exc: BaseException) -> None:
    """Look at a small call's failure: a plan limit or a sign-out holds new calls for a while."""
    if getattr(exc, "_plan_pacing_held", False):
        return
    from .small_calls import PlanCallError

    if isinstance(exc, PlanCallError):
        error = exc.error
        if error.error_type == "plan_limit":
            left = _seconds_until(error.resets_at)
            _hold(kind, HOLD_NO_RESET if left is None else left, lambda: PlanCallError(error), "plan limit")
        elif error.error_type == "signed_out":
            _hold(kind, HOLD_SIGNED_OUT, lambda: PlanCallError(error), "signed out")
        return
    typed = getattr(exc, "chatgpt_plan_error", None)
    if not typed and kind == "chatgpt":
        code = getattr(exc, "code", None)
        if code in ("chatgpt_rate_limited", "chatgpt_not_signed_in"):
            typed = (code, getattr(exc, "message", None) or str(exc))
    if kind != "chatgpt" or not typed:
        return
    code, message = typed
    if code == "chatgpt_rate_limited":
        # The reset this very response gave; else retry_after from refresh; else the one remembered for the account.
        left = _seconds_until(getattr(exc, "resets_at", None))
        if left is None:
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is None and exc.__cause__ is not None:
                retry_after = getattr(exc.__cause__, "retry_after", None)
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                left = float(retry_after)
        if left is None:
            try:
                import chatgpt_auth

                limit = chatgpt_auth.current_limit(chatgpt_auth.load_account())
                left = _seconds_until((limit or {}).get("resets_at"))
            except Exception:  # noqa: BLE001 - no reset time known: the default hold
                left = None
        _hold(kind, HOLD_NO_RESET if left is None else left, lambda: _chatgpt_error(code, message, 429), "plan limit")
    elif code == "chatgpt_not_signed_in":
        _hold(kind, HOLD_SIGNED_OUT, lambda: _chatgpt_error(code, message, 401), "signed out")


def _chatgpt_error(code: str, message: str, status: int) -> BaseException:
    from llm_resolver import LLMUnavailableError

    error = LLMUnavailableError(message, code=code, status_code=status)
    error.chatgpt_plan_error = (code, message)
    error.plan_error = (code, message)
    return error


__all__ = ["BACKGROUND_CONTEXTS", "CONCURRENCY", "HOLD_MAX", "PLAN_KINDS", "START_BURST", "STARTS_PER_MINUTE",
           "acquire", "attempt", "check", "end_turn", "in_turn", "turn_of", "note", "paces", "peak", "release", "reset",
           "running"]
