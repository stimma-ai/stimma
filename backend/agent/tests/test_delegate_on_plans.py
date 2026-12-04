"""Delegated tasks on a Claude or Antigravity plan never run Stimma's own delegate loop."""
import asyncio

import pytest

from agent.v2.tools import delegate as delegate_module
from agent.v2.tools.run_code import run_code
from agent_runtime import delegation
from agent_runtime.routing import Route

REAL_RUN_TASK = delegation.run_task
PLAN = Route(kind="antigravity", provider_id="agy", model_id="gemini-3-flash", model_slug="agy:gemini-3-flash",
             effort=None)


@pytest.fixture
def recorded(monkeypatch):
    calls = {"task": [], "loop": 0}

    async def run_task(**kwargs):
        calls["task"].append(kwargs)
        return "The child session did it."

    async def loop(**kwargs):
        calls["loop"] += 1
        return "Stimma's own loop did it.", {}

    monkeypatch.setattr(delegation, "run_task", run_task)
    monkeypatch.setattr(delegate_module, "_run_delegate_loop_inner", loop)
    return calls


def _route(monkeypatch, route):
    async def plan_route(profile_id, chat_id):
        return route

    monkeypatch.setattr(delegation, "plan_route", plan_route)


@pytest.mark.asyncio
async def test_code_delegate_on_a_plan_runs_a_child_session(session, test_chat, tmp_path, monkeypatch, recorded):
    _route(monkeypatch, PLAN)
    result = await run_code(code="print(await stimma.delegate('List the workspace.', specialist='layout-design'))",
                            session=session, chat_id=test_chat.id, workspace_dir=tmp_path)
    assert result == "The child session did it."
    assert recorded["loop"] == 0
    [call] = recorded["task"]
    assert call["route"] == PLAN and call["task"] == "List the workspace."
    assert call["specialist"] == "layout-design" and call["chat_id"] == test_chat.id
    assert call["run_control"] is not None  # a card inside keeps the code with its turn


@pytest.mark.asyncio
async def test_the_delegate_tool_on_an_api_model_is_unchanged(session, test_chat, tmp_path, monkeypatch, recorded):
    _route(monkeypatch, None)
    result = await delegate_module.delegate_tool(task="Check the files.", session=session, chat_id=test_chat.id,
                                                 workspace_dir=str(tmp_path))
    assert result == "Stimma's own loop did it."
    assert recorded["loop"] == 1 and recorded["task"] == []


@pytest.mark.asyncio
async def test_the_delegate_tool_on_a_plan_runs_a_child_session(session, test_chat, tmp_path, monkeypatch, recorded):
    _route(monkeypatch, PLAN)
    result = await delegate_module.delegate_tool(task="Check the files.", context="Be brief.", session=session,
                                                 chat_id=test_chat.id, workspace_dir=str(tmp_path))
    assert result == "The child session did it."
    assert recorded["loop"] == 0 and recorded["task"][0]["context"] == "Be brief."


@pytest.mark.asyncio
async def test_a_child_session_that_cant_run_says_why(session, test_chat, tmp_path, monkeypatch, recorded):
    _route(monkeypatch, PLAN)

    async def fails(**kwargs):
        raise delegation.TaskFailed("The Antigravity CLI isn't installed, so the delegated task couldn't run.")

    monkeypatch.setattr(delegation, "run_task", fails)
    result = await delegate_module.delegate_tool(task="x", session=session, chat_id=test_chat.id,
                                                 workspace_dir=str(tmp_path))
    assert result == "Subagent error: The Antigravity CLI isn't installed, so the delegated task couldn't run."
    assert recorded["loop"] == 0


@pytest.mark.asyncio
async def test_stimmas_loop_refuses_a_plan_model(session, test_chat, tmp_path, monkeypatch, recorded):
    class _Plan:
        provider_kind = "claude"

    async def config(slug, role="agent"):
        return _Plan()

    monkeypatch.setattr(delegate_module, "get_chat_llm_config", config)
    result, usage = await delegate_module._run_delegate_loop(
        task="x", context=None, specialist=None, max_turns=3, session=session, chat_id=test_chat.id,
        workspace_dir=str(tmp_path), project_workspace_dir=None, interrupt_checker=lambda: False,
        effective_model_slug="claude-plan:claude-opus-5-5")
    assert recorded["loop"] == 0 and usage == {}
    assert "can't run on a Claude or Antigravity plan" in result


def test_claude_subagents_get_stimmas_tools_only():
    tools = ["glob", "read_file", "bash", "ask_user", "show", "call_tool"]
    agents = delegation.claude_subagents("BASE PROMPT", tools)
    assert delegation.GENERAL in agents and "layout-design" in agents
    for agent in agents.values():
        assert agent.tool_names == ("glob", "read_file", "bash", "call_tool")
        assert agent.prompt.startswith("BASE PROMPT") and "## Delegated task" in agent.prompt
    assert "## Specialist: layout-design" in agents["layout-design"].prompt


class _Silent:
    """A child session that never says anything."""

    def __init__(self):
        self.interrupted = False

    async def send(self, turn_input):
        pass

    async def events(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def interrupt(self):
        self.interrupted = True


class _Grant:
    grant_id = "task-own"
    chat_key = ("default", 7)


@pytest.fixture
def quick_watchdog(monkeypatch):
    monkeypatch.setattr(delegation, "SILENT_SECONDS", 0.3)
    monkeypatch.setattr(delegation, "POLL_SECONDS", 0.05)


async def _job(grant_id):
    from agent_runtime.ledger import ledger

    release = asyncio.Event()

    async def work():
        await release.wait()

    return ledger.start(10_000 + len(grant_id or ""), _Grant.chat_key, "run_code", work, grant_id=grant_id), release


@pytest.mark.asyncio
async def test_the_parents_own_call_doesnt_keep_a_silent_task_alive(quick_watchdog):
    """The parent's run_code is what waits on the task, so it can't count as the task working."""
    running, release = await _job("parent-grant")
    harness = _Silent()
    try:
        with pytest.raises(delegation.TaskFailed, match="stopped responding"):
            await asyncio.wait_for(delegation._converse(harness, _Grant(), "x", lambda: False,
                                                        delegation._Task(stopped=lambda: False)), 5)
        assert harness.interrupted
    finally:
        release.set()
        await running.task


@pytest.mark.asyncio
async def test_a_task_is_kept_while_its_own_call_runs_or_waits_for_the_user(quick_watchdog):
    running, release = await _job(_Grant.grant_id)
    state = delegation._Task(stopped=lambda: False)
    converse = asyncio.ensure_future(delegation._converse(_Silent(), _Grant(), "x", lambda: False, state))
    await asyncio.sleep(0.8)
    assert not converse.done()  # its own call runs
    state.asking = 1
    release.set()
    await running.task
    await asyncio.sleep(0.8)
    assert not converse.done()  # its call waits for the chat's card
    state.asking = 0
    with pytest.raises(delegation.TaskFailed, match="stopped responding"):
        await asyncio.wait_for(converse, 5)


@pytest.mark.asyncio
async def test_inside_a_task_delegation_is_refused_plainly(session, test_chat, tmp_path, monkeypatch, recorded):
    _route(monkeypatch, PLAN)
    token = delegation.enter_task("task-own")
    try:
        result = await run_code(code="print(await stimma.delegate('a smaller piece'))",
                                session=session, chat_id=test_chat.id, workspace_dir=tmp_path)
        with pytest.raises(delegation.TaskFailed, match="can't hand work on"):
            await REAL_RUN_TASK(profile_id="default", chat_id=test_chat.id, route=PLAN, task="x")
    finally:
        delegation.leave_task(token)
    assert delegation.NESTED_TEXT in result
    assert recorded["task"] == [] and recorded["loop"] == 0


@pytest.fixture
def fresh_pacing():
    from agent_runtime import plan_pacing

    plan_pacing.reset()
    yield
    plan_pacing.reset()


@pytest.mark.asyncio
async def test_a_held_plan_starts_no_child_session_and_says_why(monkeypatch, fresh_pacing):
    from agent_runtime import errors, plan_pacing
    from agent_runtime.small_calls import PlanCallError

    async def run(*args, **kwargs):
        raise AssertionError("a child session started while the plan was held")

    monkeypatch.setattr(delegation, "_run", run)
    plan_pacing.note("antigravity", PlanCallError(errors.plan_limit(None, "limit reached")))
    with pytest.raises(delegation.TaskFailed) as failed:
        await REAL_RUN_TASK(profile_id="default", chat_id=1, route=PLAN, task="x")
    assert failed.value.error.error_type == "plan_limit"
    assert plan_pacing.running("antigravity") == 0, "a child session never takes a small call's turn"


class _Ends:
    """A child session whose turn ends on the plan's limit."""

    def __init__(self, events):
        self._events = events

    async def send(self, turn_input):
        pass

    async def events(self):
        for event in self._events:
            yield event

    async def interrupt(self):
        pass


@pytest.mark.asyncio
async def test_a_child_sessions_plan_limit_holds_the_plans_other_calls(fresh_pacing):
    from agent_runtime import plan_pacing
    from agent_runtime.drivers import base as ev
    from agent_runtime.small_calls import PlanCallError

    ended = ev.TurnEnded(session_id="s", subtype="error_during_execution", is_error=True, result="usage limit",
                         taken_in=None, usage=None, model_usage=None, api_error_status=None, terminal_reason=None)
    harness = _Ends([ev.RateLimit(status="rejected", resets_at=None, kind="five_hour", utilization=1.0), ended])
    with pytest.raises(delegation.TaskFailed) as failed:
        await delegation._converse(harness, _Grant(), "x", lambda: False, kind="claude")
    assert failed.value.error.error_type == "plan_limit"
    with pytest.raises(PlanCallError):
        plan_pacing.check("claude")


class _Rejects(_Ends):
    """An Antigravity child session whose opening message the plan refuses before working on it."""

    def __init__(self, error):
        super().__init__([])
        self._error = error

    async def events(self):
        from agent_runtime.drivers.acp import PromptRejected

        raise PromptRejected(self._error)
        yield  # pragma: no cover


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["plan_limit", "signed_out"])
async def test_a_refused_opening_message_holds_the_plans_other_calls(fresh_pacing, error_type):
    from agent_runtime import errors, plan_pacing
    from agent_runtime.small_calls import PlanCallError

    error = errors.plan_limit(None, "quota reached") if error_type == "plan_limit" else errors.signed_out("sign in")
    with pytest.raises(delegation.TaskFailed) as failed:
        await delegation._converse(_Rejects(error), _Grant(), "x", lambda: False, kind="antigravity")
    assert failed.value.error.error_type == error_type
    assert str(failed.value) == f"The delegated task didn't finish: {error.message}"
    with pytest.raises(PlanCallError):
        plan_pacing.check("antigravity")
