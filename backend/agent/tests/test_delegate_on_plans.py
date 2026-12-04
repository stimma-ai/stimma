"""Delegated tasks on a Claude or Antigravity plan never run Stimma's own delegate loop."""
import pytest

from agent.v2.tools import delegate as delegate_module
from agent.v2.tools.run_code import run_code
from agent_runtime import delegation
from agent_runtime.routing import Route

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
