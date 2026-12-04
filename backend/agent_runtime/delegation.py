"""Delegated tasks in chats on a Claude or Antigravity plan.

Stimma's own delegate loop runs a model loop of its own, which on a plan
would mean replaying a conversation into throwaway sessions. On a plan the
vendor's own agent does the work instead:

- **Claude**: Claude Code's own subagents. The chat's session is given
  subagents (:func:`claude_subagents`), each limited to Stimma's tools, and
  the main agent hands them work with Claude Code's Agent tool. Their calls
  reach Stimma over the chat's MCP connection, so every call goes through
  the chat's admission and permission checks like any other. The chat isn't
  offered ``delegate``.
- **Antigravity**: an ACP client can't define agy's subagents or limit them
  to Stimma's tools, so ``delegate`` opens a child session (:func:`run_task`):
  a new agy session on the same plan and model, with Stimma's tools under a
  grant of its own and the chat's permission checks, given the task as its
  one message. Its final reply is the result.
- ``stimma.delegate`` in code on either plan runs the same child session.

A delegated task can't ask the user anything, show results or delegate
again; a call of its that needs permission puts the chat's own card up and
waits for the answer in place (the session can't be paused and resumed the
way the chat's own turn is). At most one child session runs per plan at a
time; others wait their turn.
"""
from __future__ import annotations

import asyncio
import contextvars
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from core.logging import get_logger

from .drivers.base import Subagent
from .routing import HARNESS_KINDS, Route

log = get_logger(__name__)

# What a Claude plan chat isn't offered: Claude Code's own subagents take its place.
CLAUDE_CHAT_HIDDEN = frozenset({"delegate"})
# What a delegated task can't use: it can't delegate again, ask the user or show results.
TASK_HIDDEN = frozenset({"delegate", "ask_user", "show"})
GENERAL = "stimma-task"
MAX_TURNS = 30
# A child session that sends nothing for this long, while none of the chat's calls run, is ended.
SILENT_SECONDS = 300.0
POLL_SECONDS = 0.5

TASK_NOTE = (
    "## Delegated task\n\n"
    "The main agent handed you one task. Do it with Stimma's tools, then reply with a short summary of "
    "what you did, listing the media_ids of anything you made. You can't ask the user anything, show "
    "results or hand the work on: the main agent decides what to show. If something stops you, say what "
    "and what you need."
)
GENERAL_DESCRIPTION = (
    "Does one self-contained piece of work with Stimma's tools (a batch of generations or edits, research, "
    "a run of similar steps) and reports back a summary with the media_ids it made. Give it everything it "
    "needs in the prompt: it doesn't see this conversation. Show its results yourself afterwards."
)


def specialists() -> dict[str, str]:
    """Specialist profiles (name -> instructions), the same ones the delegate tool loads."""
    from agent.v2.tools.delegate import _SPECIALISTS_DIR, _load_specialist

    found = {}
    for path in sorted(_SPECIALISTS_DIR.glob("*.md")):
        text = _load_specialist(path.stem)
        if text:
            found[path.stem] = text
    return found


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def claude_subagents(base_prompt: str, tool_names: list[str]) -> dict[str, Subagent]:
    """The subagents a Claude plan chat's session is given: a general one and one per specialist."""
    tools = tuple(n for n in tool_names if n not in TASK_HIDDEN)
    prompt = f"{base_prompt}\n\n{TASK_NOTE}"
    agents = {GENERAL: Subagent(description=GENERAL_DESCRIPTION, prompt=prompt, tool_names=tools,
                                max_turns=MAX_TURNS)}
    for name, text in specialists().items():
        agents[name] = Subagent(
            description=f"Like {GENERAL}, with a specialist's expertise: {_first_line(text)[:300]}",
            prompt=f"{prompt}\n\n## Specialist: {name}\n\n{text}", tool_names=tools, max_turns=MAX_TURNS)
    return agents


# -- child sessions -------------------------------------------------------------------------


@dataclass
class _Task:
    stopped: Callable[[], bool]
    run_control: Any = None
    asking: int = 0  # the task's calls waiting on the chat's permission card


_TASKS: dict[str, _Task] = {}
_PLAN_LOCKS: dict[str, asyncio.Lock] = {}
# The grant of the delegated task whose call is running here (set while one of its calls runs).
_in_task: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("delegated_task", default=None)
NESTED_TEXT = ("A delegated task can't hand work on to another task. Do this part yourself, or say in your "
               "reply what's left for the main agent.")


def task_for_grant(grant_id: str) -> Optional[_Task]:
    """The running child session a grant belongs to (how its calls ask, and when they stop asking)."""
    return _TASKS.get(grant_id)


def in_task() -> bool:
    """True inside a call made by a delegated task (its run_code included)."""
    return _in_task.get() is not None


def enter_task(grant_id: str) -> contextvars.Token:
    """Mark what runs from here as part of the delegated task ``grant_id``; undo with :func:`leave_task`."""
    return _in_task.set(grant_id)


def leave_task(token: contextvars.Token) -> None:
    _in_task.reset(token)


async def plan_route(profile_id: str, chat_id: int) -> Optional[Route]:
    """The chat's route when its Agent model is a Claude or Antigravity plan model, else None."""
    from core.profile_context import ProfileScope
    from database import Chat
    from database_registry import get_database_registry

    from .routing import chat_route

    with ProfileScope(profile_id):
        async with get_database_registry().get_database(profile_id).async_session_maker() as session:
            chat = await session.get(Chat, chat_id)
            if chat is None or chat.deleted_at is not None:
                return None
            route = await chat_route(session, chat)
    return route if route is not None and route.kind in HARNESS_KINDS else None


class TaskFailed(RuntimeError):
    """The child session couldn't start or ended with an error; the message is for the model.

    ``error``: the plan's typed error, when the plan gave one (a limit, a sign-out)."""

    def __init__(self, message: str, error: Any = None) -> None:
        super().__init__(message)
        self.error = error


def _held(kind: str) -> None:
    """A child session doesn't start while the plan holds after a limit or sign-out: the same error."""
    from . import plan_pacing
    from .small_calls import PlanCallError

    try:
        plan_pacing.check(kind)
    except PlanCallError as exc:
        raise TaskFailed(exc.error.message, exc.error) from None


def _note(kind: str, error: Any) -> None:
    """A child session's plan error (a limit, a sign-out) holds the plan's other calls, as a small call's does."""
    from . import plan_pacing
    from .small_calls import PlanCallError

    if getattr(error, "error_type", None) in ("plan_limit", "signed_out"):
        plan_pacing.note(kind, PlanCallError(error))


async def run_task(*, profile_id: str, chat_id: int, route: Route, task: str, context: Optional[str] = None,
                   specialist: Optional[str] = None, max_turns: Optional[int] = None,
                   stopped: Callable[[], bool] = lambda: False, run_control: Any = None) -> str:
    """Do ``task`` in a child session of the vendor's own agent on the chat's plan; its final reply.

    The session gets Stimma's tools (minus :data:`TASK_HIDDEN`) under a grant
    of its own and isn't kept afterwards. ``stopped`` ends it early (the
    reply so far is returned). Raises :class:`TaskFailed` when it can't run, or when asked from inside a
    delegated task (it would wait for the plan's turn its own parent holds).
    """
    if in_task():
        raise TaskFailed(NESTED_TEXT)
    _held(route.kind)
    lock = _PLAN_LOCKS.setdefault(route.kind, asyncio.Lock())
    async with lock:
        if stopped():
            return "The delegated task was stopped before it started."
        _held(route.kind)   # a limit noted while it waited its turn
        return await _run(profile_id, chat_id, route, task, context, specialist, max_turns, stopped, run_control)


async def _prompt(profile_id: str, chat_id: int, context: Optional[str], specialist: Optional[str]):
    """(system prompt, workspace, tool scope, generation) for a child session of this chat."""
    from agent.v2.tools.delegate import _get_workspace_context, _load_specialist
    from core.profile_context import ProfileScope
    from database import Chat
    from database_registry import get_database_registry

    from .prompts import system_prompt
    from .tool_calls import execution_workspace_dir, tool_scope

    with ProfileScope(profile_id):
        async with get_database_registry().get_database(profile_id).async_session_maker() as session:
            chat = await session.get(Chat, chat_id)
            if chat is None or chat.deleted_at is not None:
                raise TaskFailed("This chat is no longer available, so the task was not run.")
            workspace = str(execution_workspace_dir(chat))
            parts = [await system_prompt(session, chat), TASK_NOTE]
            if specialist:
                text = _load_specialist(specialist)
                if text:
                    parts.append(f"## Specialist: {specialist}\n\n{text}")
            if context:
                parts.append(f"## Delegation Context\n\n{context}")
            files = await _get_workspace_context(session, chat_id, workspace)
            if files:
                parts.append(f"## Workspace Files\n\n{files}")
            return "\n\n".join(parts), workspace, tool_scope(chat)


async def _run(profile_id, chat_id, route, task, context, specialist, max_turns, stopped, run_control) -> str:
    from core.listener import port

    from .mcp.grants import grants
    from .mcp.tools import chat_tool_names

    from .actor import current_turn

    prompt, workspace, scope = await _prompt(profile_id, chat_id, context, specialist)
    turn = current_turn(profile_id, chat_id)  # the task's calls are recorded under the turn it runs in
    token, grant = grants.issue_child(profile_id=profile_id, chat_id=chat_id, workspace_dir=workspace,
                                      tool_scope=scope, generation=getattr(turn, "generation", 0),
                                      model_slug=route.model_slug, hidden=TASK_HIDDEN)
    task_state = _TASKS[grant.grant_id] = _Task(stopped=stopped, run_control=run_control)
    harness = None
    scratch: Optional[Path] = None
    try:
        mcp_url = f"http://127.0.0.1:{port()}/agent-mcp/"
        tools = chat_tool_names(scope, TASK_HIDDEN)
        if route.kind == "claude":
            harness = await _claude(route, prompt, workspace, mcp_url, token, tools, max_turns)
        else:
            scratch = Path(tempfile.mkdtemp(prefix="stimma-agy-task-"))
            harness = await _agy(route, prompt, workspace, mcp_url, token, tools)
        await _check_attached(grant.grant_id, route.kind)
        return await _converse(harness, grant, task, stopped, task_state, kind=route.kind)
    finally:
        _TASKS.pop(grant.grant_id, None)
        if harness is not None:
            await asyncio.shield(harness.close())
        grants.revoke_grant(grant.grant_id)
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


async def _claude(route: Route, prompt: str, workspace: str, mcp_url: str, token: str, tools: list[str],
                  max_turns: Optional[int]):
    from ai_connections.claude import provider as claude
    from config import get_settings

    from .drivers.base import SessionSpec
    from .drivers.claude import ClaudeSession, ToolsNotConnected

    located = await claude.locate()
    if located is None:
        raise TaskFailed("Claude Code isn't installed, so the delegated task couldn't run.")
    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    spec = SessionSpec(program=str(located.path), declared_env=declared, cwd=workspace, system_prompt=prompt,
                       mcp_url=mcp_url, mcp_token=token, tool_names=tools, model=route.model_id,
                       effort=route.effort, persist=False, max_turns=min(max_turns or MAX_TURNS, MAX_TURNS))
    harness = ClaudeSession(spec)
    try:
        await harness.start()
    except ToolsNotConnected as exc:
        raise TaskFailed("The delegated task's session couldn't reach Stimma's tools. Try again.") from exc
    except (OSError, asyncio.TimeoutError) as exc:
        raise TaskFailed(f"Claude Code didn't start for the delegated task ({type(exc).__name__}). "
                         "Try again.") from exc
    return harness


async def _agy(route: Route, prompt: str, workspace: str, mcp_url: str, token: str, tools: list[str]):
    from ai_connections.antigravity import provider as agy
    from config import get_settings

    from .drivers import acp
    from .drivers.base import SessionSpec

    located = await agy.locate()
    if located is None:
        raise TaskFailed("The Antigravity CLI isn't installed, so the delegated task couldn't run.")
    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    spec = SessionSpec(program=str(located.path), declared_env=declared, cwd=workspace, system_prompt=prompt,
                       mcp_url=mcp_url, mcp_token=token, tool_names=tools, model=route.model_id,
                       effort=route.effort, persist=False)
    # Stimma's own agy folder, the one chats use; the conversation is removed at close.
    harness = acp.AcpSession(spec, sign_in_guard=True, store=acp.chat_store())
    try:
        await harness.start()
    except acp.NotReady as exc:
        await asyncio.shield(harness.close())
        _note(route.kind, exc.error)
        raise TaskFailed(exc.error.message, exc.error) from None
    except (asyncio.TimeoutError, acp.SessionLost, OSError) as exc:
        await asyncio.shield(harness.close())
        raise TaskFailed(f"The Antigravity CLI didn't start for the delegated task ({type(exc).__name__}). "
                         "Try again.") from None
    return harness


async def _check_attached(grant_id: str, kind: str) -> None:
    from .mcp.endpoint import endpoint

    if kind == "antigravity":
        from .drivers.acp import _tools_attached
        attached = await _tools_attached(endpoint, grant_id)
    else:
        attached = {"initialize", "tools/list"} <= endpoint.attached(grant_id)
    if not attached:
        raise TaskFailed("The delegated task's session couldn't reach Stimma's tools. Try again.")


def _busy(grant, state: Optional[_Task]) -> bool:
    """The task is working without saying anything: one of its own calls runs, or waits for the user."""
    from .ledger import ledger

    return bool(ledger.running_for_grant(grant.grant_id)) or bool(state is not None and state.asking)


async def _converse(harness, grant, task: str, stopped: Callable[[], bool], state: Optional[_Task] = None, *,
                    kind: str = "") -> str:
    """Send the task as the session's one message and read until its turn ends; the final reply.

    A session that says nothing for :data:`SILENT_SECONDS` is ended, unless one
    of the task's own calls is running or waiting on the chat's card. The
    parent's calls don't count: the parent may be the one waiting on this task."""
    from . import dispatch
    from .drivers import base as ev
    from .drivers.acp import PromptRejected
    await harness.send(ev.TurnInput(uid=uuid.uuid4().hex, text=task, opens_turn=True))
    texts: list[str] = []  # the reply since the last tool result
    loop = asyncio.get_running_loop()
    seen = loop.time()
    events = harness.events()
    pending: Optional[asyncio.Future] = None
    limited: Optional[ev.RateLimit] = None   # the plan said its limit is reached
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(events.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=POLL_SECONDS)
            if stopped():
                await harness.interrupt()
                return ("\n\n".join(texts) + "\n\n" if texts else "") + "(The delegated task was stopped.)"
            if not done:
                if _busy(grant, state):
                    seen = loop.time()
                elif loop.time() - seen > SILENT_SECONDS:
                    await harness.interrupt()
                    raise TaskFailed("The delegated task stopped responding, so it was ended.")
                continue
            future, pending = pending, None
            try:
                event = future.result()
            except StopAsyncIteration:
                raise TaskFailed("The delegated task's session ended before it finished.") from None
            except PromptRejected as exc:
                # The plan refused the task's message before working on it (a limit, a sign-out):
                # held like a failed turn, with the same error.
                _note(kind, exc.error)
                raise TaskFailed(f"The delegated task didn't finish: {exc.error.message}", exc.error) from None
            seen = loop.time()
            if isinstance(event, ev.Text):
                texts.append(event.text)
            elif isinstance(event, ev.RateLimit) and event.status == "rejected":
                limited = event
            elif isinstance(event, ev.ToolResultCommitted):
                texts = []
                await dispatch.confirm_delivered(grant, event.tool_use_id, event.text)
            elif isinstance(event, ev.TurnEnded):
                if event.is_error:
                    from . import errors

                    given = getattr(event, "error", None)
                    error = given or errors.from_turn(event.result, event.api_error_status, event.subtype,
                                                      limited.resets_at if limited else None, limited is not None)
                    _note(kind, error)
                    message = getattr(given, "message", None) or (event.result or "it stopped with an error")
                    raise TaskFailed(f"The delegated task didn't finish: {message}", error)
                reply = "\n\n".join(t for t in texts if t).strip() or (event.result or "").strip()
                return reply or "The delegated task finished without a reply."
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
