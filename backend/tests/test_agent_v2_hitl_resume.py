"""Answering permission and ask_user cards, and resuming the agent after."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from agent.hitl import HumanActionRequest, HumanActionRequired
from agent.v2 import service
from agent.v2.tools import delegate
from database import Chat, ChatItem
from llm import LLMResponse, ToolCall
from tests.helpers.ws import MockWebSocketManager


async def _items(session, chat_id, item_type):
    return (await session.scalars(select(ChatItem).where(
        ChatItem.chat_id == chat_id, ChatItem.item_type == item_type,
    ).order_by(ChatItem.id))).all()


async def _add_request(session, chat_id, action: dict) -> ChatItem:
    item = ChatItem(chat_id=chat_id, item_type="hitl_request", item_metadata=json.dumps(action))
    session.add(item)
    await session.commit()
    return item


@pytest.mark.asyncio
async def test_answer_resolves_the_card_it_names(db_session, monkeypatch):
    """A background permission card and a later question: each answer reaches its own."""
    from agent.v2 import tool_permission_gate
    from routes.chats import HITLResponseRequest, apply_human_response

    async with db_session() as session:
        chat = Chat(name="Two cards", generation_settings=json.dumps({
            "_v2_ask_pending": {"tool_call_id": "ask_1", "turn": 0, "remaining_tool_calls": []},
        }))
        session.add(chat)
        await session.commit()
        permission = await _add_request(session, chat.id, {
            "type": "v2_tool_permission", "tool_call_id": "gen",
            "v2_tool_args": {"tool_id": "test:gen", "_inprocess_request_id": "req-a"},
        })
        question = await _add_request(session, chat.id, {"type": "ask_user", "tool_call_id": "ask_1"})
        future = asyncio.get_event_loop().create_future()
        monkeypatch.setitem(tool_permission_gate._PENDING, "req-a", future)
        resume = AsyncMock()
        monkeypatch.setattr("agent.resume_agent_after_hitl", resume)
        monkeypatch.setattr("routes.chats.ws_manager", MockWebSocketManager())

        await apply_human_response(chat.id, HITLResponseRequest(
            approved=True, scope="once", request_item_id=permission.id,
        ), session, wait=True)
        assert future.result() == {"approved": True, "scope": "once"}
        resume.assert_not_awaited()

        await apply_human_response(chat.id, HITLResponseRequest(
            answer="Blue", request_item_id=question.id,
        ), session, wait=True)
        resume.assert_awaited_once()
        assert resume.await_args.kwargs["action_type"] == "ask_user"
        assert resume.await_args.kwargs["response_data"]["answer"] == "Blue"

        responses = await _items(session, chat.id, "hitl_response")
        assert [json.loads(r.item_metadata)["request_item_id"] for r in responses] == [permission.id, question.id]


@pytest.mark.asyncio
async def test_desktop_answer_is_recorded_then_resumes_in_background(db_session, monkeypatch):
    from routes import chats
    from routes.chats import HITLResponseRequest, submit_human_response

    async with db_session() as session:
        chat = Chat(name="Quick answer", generation_settings=json.dumps({
            "_v2_pending": {"tool_name": "bash", "tool_call_id": "sh", "fn_arguments": "{}"},
        }))
        session.add(chat)
        await session.commit()
        request = await _add_request(session, chat.id, {"type": "v2_tool_permission", "tool_call_id": "sh"})
        started = []

        async def background(*args):
            started.append(args)

        monkeypatch.setattr(chats, "_resume_after_hitl_background", background)
        inline = AsyncMock()
        monkeypatch.setattr("agent.resume_agent_after_hitl", inline)
        monkeypatch.setattr("routes.chats.ws_manager", MockWebSocketManager())

        body = HITLResponseRequest(approved=True, scope="once", request_item_id=request.id)
        assert await submit_human_response(chat.id, body, session) == {"success": True}
        inline.assert_not_awaited()
        responses = await _items(session, chat.id, "hitl_response")
        assert len(responses) == 1
        await asyncio.sleep(0)
        assert len(started) == 1 and started[0][2] == "v2_tool_permission"

        # A second click finds it answered instead of resuming twice.
        with pytest.raises(HTTPException) as error:
            await submit_human_response(chat.id, body, session)
        assert error.value.status_code == 400
        assert len(started) == 1


@pytest.mark.asyncio
async def test_resume_skips_saving_an_answer_already_recorded(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "get_workspace_dir", lambda *args: tmp_path)
    monkeypatch.setattr(service, "get_project_workspace", lambda *args: None)
    monkeypatch.setattr(service, "_run_agentic_loop", AsyncMock())
    async with db_session() as session:
        chat = Chat(name="Answered", generation_settings=json.dumps({
            "_v2_ask_pending": {"tool_call_id": "ask_1", "turn": 0, "remaining_tool_calls": []},
        }))
        session.add(chat)
        await session.commit()
        await service.resume_after_ask_user(
            chat, {"answer": "Yes"}, session, MockWebSocketManager(), response_persisted=True,
        )
        assert await _items(session, chat.id, "hitl_response") == []
        assert [r.tool_result for r in await _items(session, chat.id, "tool_result")] == ["Yes"]


def _delegate_pending(parent_item_id):
    return {
        "tool_name": "bash", "tool_call_id": "inner", "fn_arguments": '{"command": "ls"}',
        "turn": 0, "remaining_tool_calls": [],
        "delegate_state": {
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
            "task": "List files", "max_turns": 3, "delegate_turn": 0,
            "parent_item_id": parent_item_id, "parent_turn": 0, "parent_remaining": [],
            "remaining_tools": [],
        },
    }


@pytest.mark.asyncio
async def test_resumed_delegate_answers_the_model_call_and_can_pause_again(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "get_workspace_dir", lambda *args: tmp_path)
    monkeypatch.setattr(service, "get_project_workspace", lambda *args: None)
    loop = AsyncMock()
    monkeypatch.setattr(service, "_run_agentic_loop", loop)
    async with db_session() as session:
        chat = Chat(name="Delegate")
        session.add(chat)
        await session.commit()
        parent = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name="delegate", tool_call_id="call_delegate")
        session.add(parent)
        await session.commit()

        # Finishes: its summary answers the model's own call id.
        chat.generation_settings = json.dumps({"_v2_pending": _delegate_pending(parent.id)})
        await session.commit()
        monkeypatch.setattr(delegate, "_run_delegate_loop", AsyncMock(return_value=("Three files.", {})))
        await service.resume_after_hitl(chat, {"approved": True, "scope": "once"}, session, MockWebSocketManager())
        results = await _items(session, chat.id, "tool_result")
        assert [(r.tool_call_id, r.tool_result) for r in results] == [("call_delegate", "Three files.")]
        loop.assert_awaited_once()

        # Pauses again: that is a new card, not a failed turn.
        chat.generation_settings = json.dumps({"_v2_pending": _delegate_pending(parent.id)})
        await session.commit()
        action = HumanActionRequest(type="v2_tool_permission", prompt="Run it", node_id="inner")
        monkeypatch.setattr(delegate, "_run_delegate_loop", AsyncMock(side_effect=HumanActionRequired(action)))
        ws = MockWebSocketManager()
        await service.resume_after_hitl(chat, {"approved": True, "scope": "once"}, session, ws)
        assert await _items(session, chat.id, "error") == []
        assert all(b[1].get("reason") != "error" for b in ws.get_broadcasts("agent_stopped"))


def _delegate_fakes(monkeypatch, tools, replies=()):
    monkeypatch.setattr(delegate, "get_all_tools", lambda: tools)
    monkeypatch.setattr(delegate, "_get_delegate_tools_schema", lambda: [{"type": "function"}])
    monkeypatch.setattr(delegate, "get_chat_llm_config", AsyncMock(return_value=SimpleNamespace(max_context_tokens=32768)))
    sent, pending = [], list(replies)

    async def completion(config, messages, **kwargs):
        sent.append(json.loads(json.dumps(messages)))
        return pending.pop(0)

    monkeypatch.setattr(delegate, "llm_completion", completion)
    return sent


def _call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.mark.asyncio
async def test_delegate_runs_the_call_allowed_once_then_checks_the_next(db_session, tmp_path, monkeypatch):
    bash = SimpleNamespace(handler=AsyncMock(return_value="file.txt"))
    _delegate_fakes(monkeypatch, {"bash": bash})
    monkeypatch.setattr(delegate, "_delegate_needs_permission", AsyncMock(return_value=True))
    async with db_session() as session:
        chat = Chat(name="Allow once")
        session.add(chat)
        await session.commit()
        first, second = _call("c1", "bash", '{"command": "ls"}'), _call("c2", "bash", '{"command": "rm x"}')
        with pytest.raises(HumanActionRequired):
            await delegate._run_delegate_loop(
                task="Tidy", context=None, specialist=None, max_turns=3, session=session,
                chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
                interrupt_checker=lambda: False, parent_item_id=None,
                ws_manager=MockWebSocketManager(), chat=chat,
                resume_messages=[
                    {"role": "assistant", "content": None, "tool_calls": [_call("c0", "bash", '{"command": "ls')]},
                    {"role": "tool", "tool_call_id": "c0", "content": "Error"},
                    {"role": "assistant", "content": None, "tool_calls": [first, second]},
                ],
                resume_pending_tool=first, resume_remaining_tools=[second],
            )
        bash.handler.assert_awaited_once()
        pending = json.loads(chat.generation_settings)["_v2_pending"]
        assert pending["tool_call_id"] == "c2"
        # Torn arguments saved by an older build are sanitized on resume.
        saved = pending["delegate_state"]["messages"][0]["tool_calls"][0]["function"]["arguments"]
        assert json.loads(saved)["_malformed_arguments"]


@pytest.mark.asyncio
async def test_delegate_answers_unusable_arguments_and_loads_skills_into_its_history(db_session, tmp_path, monkeypatch):
    seen = []

    async def skill_handler(**kwargs):
        seen.append(set(kwargs["_loaded_skills"]))
        if kwargs["name"] in kwargs["_loaded_skills"]:
            return "already loaded"
        kwargs["_injected_messages"].append({"skill_name": "pack/brand", "content": "Brand rules: teal."})
        return "Loaded skill 'Brand'."

    sent = _delegate_fakes(monkeypatch, {"skill": SimpleNamespace(handler=skill_handler)}, [
        LLMResponse(tool_calls=[
            ToolCall(id="a", name="bash", arguments='{"command": "ls'),
            ToolCall(id="b", name="bash", arguments='["ls"]'),
            ToolCall(id="c", name="skill", arguments='{"name": "brand"}'),
        ]),
        LLMResponse(tool_calls=[ToolCall(id="d", name="skill", arguments='{"name": "brand"}')]),
        LLMResponse(content="Done."),
    ])
    # Every call is checked (the task finds its chat itself); only the shell ones would ask.
    needs_permission = AsyncMock(side_effect=lambda name, *args, **kwargs: name == "bash")
    monkeypatch.setattr(delegate, "_delegate_needs_permission", needs_permission)
    async with db_session() as session:
        chat = Chat(name="Torn args")
        session.add(chat)
        await session.commit()
        result, _ = await delegate._run_delegate_loop(
            task="Brand it", context=None, specialist=None, max_turns=4, session=session,
            chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
            interrupt_checker=lambda: False, ws_manager=MockWebSocketManager(), chat=None,
        )
    assert result == "Done."
    messages = sent[1]
    results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert "not valid JSON" in results["a"] and "JSON object" in results["b"]
    assert messages[-1] == {"role": "user", "name": "_stimma_context", "content": "Brand rules: teal."}
    # The provider is never sent the torn arguments back.
    replayed = [m for m in messages if m.get("tool_calls")][0]["tool_calls"]
    assert json.loads(replayed[0]["function"]["arguments"])["_malformed_arguments"]
    assert seen == [set(), {"brand", "pack/brand"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("started_in, then", [("a turn", "it ended"), ("a turn", "another began"),
                                              ("no turn", "one began")])
async def test_a_delegated_task_runs_only_while_the_turn_it_started_in_runs(db_session, tmp_path, monkeypatch,
                                                                           started_in, then):
    from agent_runtime.actor import actors

    async with db_session() as session:
        chat = Chat(name="Delegated")
        session.add(chat)
        await session.commit()
    actor = actors.get("default", chat.id)
    actor.turn = SimpleNamespace() if started_in == "a turn" else None

    async def step(**kwargs):
        # Meanwhile the chat's turns moved on (the harness gave up on the call, say).
        actor.turn = None if then == "it ended" else SimpleNamespace()
        return "one step done"

    sent = _delegate_fakes(monkeypatch, {"noop": SimpleNamespace(handler=step)}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="noop", arguments="{}"),
                                ToolCall(id="b", name="noop", arguments="{}")]),
        LLMResponse(content="Never asked for."),
    ])
    try:
        async with db_session() as session:
            result, _ = await delegate._run_delegate_loop(
                task="Do two steps", context=None, specialist=None, max_turns=4, session=session,
                chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
                interrupt_checker=lambda: False, ws_manager=MockWebSocketManager(), chat=None,
            )
    finally:
        actor.turn = None
        await actors.forget("default", chat.id)
    assert result == "Subagent was interrupted."
    assert len(sent) == 1, "no model request beside another turn"


async def _code_card(session_maker, chat_id):
    for item in reversed(await _items_fresh(session_maker, chat_id, "hitl_request")):
        args = json.loads(item.item_metadata).get("v2_tool_args") or {}
        if args.get("_inprocess_request_id"):
            return item, args
    return None, None


async def _items_fresh(session_maker, chat_id, item_type):
    async with session_maker() as session:
        return await _items(session, chat_id, item_type)


@pytest.mark.asyncio
async def test_a_chat_wide_grant_from_a_task_in_code_holds_for_its_next_shell_call(db_session, tmp_path, monkeypatch):
    """A delegated task started by code asks with the chat's card; "for this chat" covers the task's next call."""
    from routes.chats import HITLResponseRequest, apply_human_response

    ws = MockWebSocketManager()
    monkeypatch.setattr("utils.websocket.ws_manager", ws)
    monkeypatch.setattr("routes.chats.ws_manager", ws)
    bash = SimpleNamespace(handler=AsyncMock(side_effect=["Linux one", "Linux two"]))
    _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "uname -s && echo one"}')]),
        LLMResponse(tool_calls=[ToolCall(id="b", name="bash", arguments='{"command": "uname -a && echo two"}')]),
        LLMResponse(content="Both checked."),
    ])
    async with db_session() as session:
        chat = Chat(name="Task in code")
        session.add(chat)
        await session.commit()
    async with db_session() as session:
        task = asyncio.create_task(delegate._run_delegate_loop(
            task="Check the shell twice", context=None, specialist=None, max_turns=4, session=session,
            chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
            interrupt_checker=lambda: False, parent_item_id=None, ws_manager=None, approvals="wait",
        ))
        async with asyncio.timeout(10):
            while (await _code_card(db_session, chat.id))[0] is None:
                await asyncio.sleep(0.05)
        card, args = await _code_card(db_session, chat.id)
        assert args["_v2_tool_name"] == "bash" and args["command"] == "uname -s && echo one"
        bash.handler.assert_not_awaited()
        async with db_session() as answer_session:
            await apply_human_response(chat.id, HITLResponseRequest(
                approved=True, scope="chat", request_item_id=card.id), answer_session, wait=True)
        result, _ = await asyncio.wait_for(task, 10)
    assert result == "Both checked."
    assert [c.kwargs["command"] for c in bash.handler.await_args_list] == ["uname -s && echo one",
                                                                          "uname -a && echo two"]
    assert len(await _items_fresh(db_session, chat.id, "hitl_request")) == 1, "asked again after a chat-wide grant"
    async with db_session() as session:
        saved = json.loads((await session.get(Chat, chat.id)).agent_tool_config)
    assert saved["v2_permissions"]["bash"] == "allow"


@pytest.mark.asyncio
async def test_a_task_whose_chat_is_gone_runs_nothing_that_could_need_permission(db_session, tmp_path, monkeypatch):
    from datetime import datetime

    bash = SimpleNamespace(handler=AsyncMock(return_value="ran"))
    sent = _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "uname -s"}')]),
        LLMResponse(content="Could not."),
    ])
    async with db_session() as session:
        chat = Chat(name="Gone", deleted_at=datetime.utcnow())
        session.add(chat)
        await session.commit()
        result, _ = await delegate._run_delegate_loop(
            task="Check", context=None, specialist=None, max_turns=3, session=session, chat_id=chat.id,
            workspace_dir=str(tmp_path), project_workspace_dir=None, interrupt_checker=lambda: False,
        )
    assert result == "Could not."
    bash.handler.assert_not_awaited()
    assert delegate.NO_CHAT_TO_ASK_TEXT in [m["content"] for m in sent[1] if m["role"] == "tool"]


@pytest.mark.asyncio
async def test_a_task_runs_a_workspace_command_the_way_the_chat_does(db_session, tmp_path, monkeypatch):
    """Not asked about, because it never reaches a shell: it runs through workspace capabilities."""
    bash = SimpleNamespace(handler=AsyncMock(return_value="real shell"))
    in_workspace = AsyncMock(return_value="42")
    monkeypatch.setattr("agent.v2.workspace_commands.run_workspace_command", in_workspace)
    _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "python -c \'print(41+1)\'"}')]),
        LLMResponse(content="It is 42."),
    ])
    async with db_session() as session:
        chat = Chat(name="Workspace command")
        session.add(chat)
        await session.commit()
        result, _ = await delegate._run_delegate_loop(
            task="Compute", context=None, specialist=None, max_turns=3, session=session, chat_id=chat.id,
            workspace_dir=str(tmp_path), project_workspace_dir=None, interrupt_checker=lambda: False, chat=chat,
        )
    assert result == "It is 42."
    in_workspace.assert_awaited_once()
    bash.handler.assert_not_awaited()


def test_waiting_for_the_user_keeps_code_with_its_turn():
    from agent.v2.background import RunControl

    control = RunControl()
    assert control.holds_turn(120, now=1000.0) is None
    control.begin_user_wait()
    assert control.holds_turn(120, now=1000.0) == 5.0
    control.end_user_wait()
    ended = control.user_wait_ended
    # After the answer the run gets its full time again.
    assert control.holds_turn(120, now=ended + 20) == pytest.approx(100)
    assert control.holds_turn(120, now=ended + 121) is None


@pytest.mark.asyncio
async def test_skill_invoke_checks_the_history_it_is_given(monkeypatch):
    from agent.v2.tools import skill

    assert "already loaded" in await skill.skill_tool(action="invoke", name="brand", _loaded_skills={"brand"})
    found = SimpleNamespace(skill=SimpleNamespace(qualified_name="pack/brand"))
    monkeypatch.setattr(skill, "load_skill", lambda name: found)
    assert "already loaded" in await skill.skill_tool(action="invoke", name="brand", _loaded_skills={"pack/brand"})


@pytest.mark.asyncio
async def test_unusable_tool_arguments_get_an_error_result_not_a_prompt(db_session, tmp_path, monkeypatch):
    async with db_session() as session:
        chat = Chat(name="Torn bash")
        session.add(chat)
        await session.commit()
        monkeypatch.setattr(service, "get_workspace_dir", lambda *args: tmp_path)
        monkeypatch.setattr(service, "get_project_workspace", lambda *args: None)
        monkeypatch.setattr(service, "resolve_agent_config", AsyncMock(return_value=SimpleNamespace(
            additional_instructions="", global_memory="", project_memory="",
        )))
        monkeypatch.setattr(service, "_raise_if_interrupted", lambda *args: None)
        monkeypatch.setattr(service, "get_chat_llm_config", AsyncMock(return_value=SimpleNamespace(max_context_tokens=32768)))
        monkeypatch.setattr(service, "build_messages", AsyncMock(return_value=([{"role": "user", "content": "Go."}], 10)))
        monkeypatch.setattr(service, "_needs_permission", AsyncMock(return_value=True))
        completion = AsyncMock(side_effect=[
            LLMResponse(tool_calls=[
                ToolCall(id="a", name="bash", arguments='{"command": "ls'),
                ToolCall(id="b", name="ask_user", arguments='"Which one?"'),
            ]),
            LLMResponse(content="Let me try that again."),
        ])
        monkeypatch.setattr(service, "llm_completion", completion)
        await service._run_agentic_loop_inner(chat, session, MockWebSocketManager(), max_turns=3)
        assert completion.await_count == 2
        assert await _items(session, chat.id, "hitl_request") == []
        results = {r.tool_call_id: r.tool_result for r in await _items(session, chat.id, "tool_result")}
        assert "not valid JSON" in results["a"] and "JSON object" in results["b"]


@pytest.mark.asyncio
async def test_resume_point_of_another_call_is_left_alone(db_session, monkeypatch):
    loop = AsyncMock()
    monkeypatch.setattr(service, "_run_agentic_loop", loop)
    async with db_session() as session:
        slot = {"tool_call_id": "ask_new", "turn": 0, "remaining_tool_calls": []}
        chat = Chat(name="Moved", generation_settings=json.dumps({"_v2_ask_pending": slot}))
        session.add(chat)
        await session.commit()
        await service.resume_after_ask_user(
            chat, {"answer": "Old"}, session, MockWebSocketManager(),
            response_persisted=True, expected_tool_call_id="ask_old",
        )
        loop.assert_not_awaited()
        assert await _items(session, chat.id, "tool_result") == []
        assert json.loads(chat.generation_settings)["_v2_ask_pending"] == slot


@pytest.mark.asyncio
async def test_an_old_gate_card_cannot_release_a_new_gate(monkeypatch):
    from agent.v2 import tool_permission_gate as gate

    async def ask(*args, **kwargs):
        return "ask"

    async def no_card(**kwargs):
        pass

    async def no_close(*args):
        pass

    monkeypatch.setattr(gate, "_configured_decision", ask)
    monkeypatch.setattr(gate, "_create_permission_card", no_card)
    monkeypatch.setattr(gate, "_close_permission_card", no_close)
    first = asyncio.create_task(gate.ensure_tool_permission(chat_id=41, tool_id="p:t", kwargs={}, run_cache={}))
    await asyncio.sleep(0.01)
    old_id = gate._live_request_id(41, "p:t")
    first.cancel()  # e.g. the run stopped; its card stays in history
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(gate.ensure_tool_permission(chat_id=41, tool_id="p:t", kwargs={}, run_cache={}))
    await asyncio.sleep(0.01)
    assert not gate.resolve_pending_permission(old_id, {"approved": True, "scope": "once"})
    assert not second.done()
    assert gate.resolve_pending_permission(gate._live_request_id(41, "p:t"), {"approved": True, "scope": "once"})
    await asyncio.wait_for(second, timeout=1)


@pytest.mark.asyncio
async def test_a_run_waits_for_the_chat_task_it_finds_then_claims_the_chat():
    release = asyncio.Event()

    async def running():
        await service.claim_chat_task(42)
        await release.wait()

    holder = asyncio.create_task(running())
    await asyncio.sleep(0)
    waiter = asyncio.create_task(service.claim_chat_task(42))
    await asyncio.sleep(0.01)
    assert not waiter.done()
    release.set()
    await asyncio.wait_for(waiter, timeout=1)
    assert service.get_active_task(42) is waiter
    await holder


@pytest.mark.asyncio
async def test_stop_while_the_card_is_saved_leaves_no_gate_to_join(monkeypatch):
    from agent.v2 import tool_permission_gate as gate

    async def ask(*args, **kwargs):
        return "ask"

    saving = asyncio.Event()
    closed = []

    async def slow_card(**kwargs):
        saving.set()
        await asyncio.sleep(10)

    async def close(session_maker, chat_id, request_id):
        closed.append(request_id)

    monkeypatch.setattr(gate, "_configured_decision", ask)
    monkeypatch.setattr(gate, "_create_permission_card", slow_card)
    monkeypatch.setattr(gate, "_close_permission_card", close)
    first = asyncio.create_task(gate.ensure_tool_permission(chat_id=43, tool_id="p:t", kwargs={}, run_cache={}))
    await saving.wait()
    old_id = gate._live_request_id(43, "p:t")
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert gate._live_request_id(43, "p:t") is None
    assert not gate.is_pending_permission(old_id)
    assert closed == [old_id]


@pytest.mark.asyncio
async def test_a_generation_named_inside_its_parameters_needs_permission(db_session):
    """call_tool lifts a nested tool_id and runs it, so the check must see it there too."""
    from agent_runtime.tool_calls import needs_permission

    async with db_session() as session:
        chat = Chat(name="Nested", agent_tool_config=json.dumps({"allowed_tools": ["comfyui:approved"]}))
        session.add(chat)
        await session.commit()
        nested = json.dumps({"parameters": {"tool_id": "comfyui:unapproved", "prompt": "a fox"}})
        assert await needs_permission("call_tool", nested, chat, session)
        # Named in both places, the top-level one runs and is the one checked.
        both = json.dumps({"tool_id": "comfyui:approved",
                           "parameters": {"tool_id": "comfyui:unapproved", "prompt": "a fox"}})
        assert not await needs_permission("call_tool", both, chat, session)
        # Parameters sent as a JSON string are read the same way.
        as_text = json.dumps({"parameters": json.dumps({"tool_id": "comfyui:unapproved", "prompt": "a fox"})})
        assert await needs_permission("call_tool", as_text, chat, session)


@pytest.mark.asyncio
async def test_a_task_in_code_asks_before_a_generation_named_inside_its_parameters(db_session, tmp_path,
                                                                                    monkeypatch):
    from routes.chats import HITLResponseRequest, apply_human_response

    ws = MockWebSocketManager()
    monkeypatch.setattr("utils.websocket.ws_manager", ws)
    monkeypatch.setattr("routes.chats.ws_manager", ws)
    generate = SimpleNamespace(handler=AsyncMock(return_value="<result media_id=7 />"))
    _delegate_fakes(monkeypatch, {"call_tool": generate}, [
        LLMResponse(tool_calls=[ToolCall(id="g", name="call_tool", arguments=json.dumps(
            {"parameters": {"tool_id": "comfyui:unapproved", "prompt": "a lighthouse"}}))]),
        LLMResponse(content="Made it."),
    ])
    async with db_session() as session:
        chat = Chat(name="Nested in code")
        session.add(chat)
        await session.commit()
    async with db_session() as session:
        task = asyncio.create_task(delegate._run_delegate_loop(
            task="Make a lighthouse", context=None, specialist=None, max_turns=3, session=session,
            chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
            interrupt_checker=lambda: False, parent_item_id=None, ws_manager=None, approvals="wait",
        ))
        async with asyncio.timeout(10):
            while (await _code_card(db_session, chat.id))[0] is None:
                await asyncio.sleep(0.05)
        card, args = await _code_card(db_session, chat.id)
        generate.handler.assert_not_awaited()
        assert args["_v2_tool_name"] == "call_tool" and args["tool_id"] == "comfyui:unapproved"
        assert args["parameters"] == {"prompt": "a lighthouse"}
        async with db_session() as answer_session:
            await apply_human_response(chat.id, HITLResponseRequest(
                approved=True, scope="once", request_item_id=card.id), answer_session, wait=True)
        result, _ = await asyncio.wait_for(task, 10)
    assert result == "Made it."
    ran = generate.handler.await_args.kwargs
    assert ran["tool_id"] == "comfyui:unapproved" and ran["parameters"] == {"prompt": "a lighthouse"}


@pytest.mark.asyncio
async def test_the_chat_delegate_pauses_with_the_arguments_that_run(db_session, tmp_path, monkeypatch):
    from agent.hitl import HumanActionRequired

    generate = SimpleNamespace(handler=AsyncMock(return_value="made"))
    _delegate_fakes(monkeypatch, {"call_tool": generate}, [
        LLMResponse(tool_calls=[ToolCall(id="g", name="call_tool", arguments=json.dumps(
            {"parameters": {"tool_id": "comfyui:unapproved", "prompt": "a lighthouse"}}))]),
    ])
    async with db_session() as session:
        chat = Chat(name="Delegate tool")
        session.add(chat)
        await session.commit()
        with pytest.raises(HumanActionRequired) as raised:
            await delegate._run_delegate_loop(
                task="Make a lighthouse", context=None, specialist=None, max_turns=3, session=session,
                chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
                interrupt_checker=lambda: False, chat=chat)
        saved = json.loads((await session.get(Chat, chat.id)).generation_settings)["_v2_pending"]
    shown = raised.value.action.v2_tool_args
    assert json.loads(saved["fn_arguments"]) == {"tool_id": "comfyui:unapproved",
                                                 "parameters": {"prompt": "a lighthouse"}}
    assert shown["_v2_tool_name"] == "call_tool" and shown["tool_id"] == "comfyui:unapproved"
    assert shown["parameters"] == {"prompt": "a lighthouse"}
    generate.handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_card_inside_code_nobody_answers_ends_the_task(db_session, tmp_path, monkeypatch):
    """The code stays with its turn while its task waits, so the wait has an end; the card closes."""
    from agent.v2 import tool_permission_gate

    monkeypatch.setattr(tool_permission_gate, "APPROVAL_WAIT_SECONDS", 0.4)
    ws = MockWebSocketManager()
    monkeypatch.setattr("utils.websocket.ws_manager", ws)
    bash = SimpleNamespace(handler=AsyncMock(return_value="ran"))
    _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "uname -s && echo one"}')]),
    ])
    async with db_session() as session:
        chat = Chat(name="Unanswered")
        session.add(chat)
        await session.commit()
    async with db_session() as session:
        result, _ = await asyncio.wait_for(delegate._run_delegate_loop(
            task="Check the shell", context=None, specialist=None, max_turns=3, session=session,
            chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
            interrupt_checker=lambda: False, parent_item_id=None, ws_manager=None, approvals="wait",
        ), 10)
    assert "didn't answer" in result and "uname -s && echo one" in result
    bash.handler.assert_not_awaited()
    card, _ = await _code_card(db_session, chat.id)
    assert json.loads(card.item_metadata).get("closed") is True


@pytest.mark.asyncio
async def test_code_left_running_after_its_turn_cannot_start_a_task(db_session, tmp_path, monkeypatch):
    """A task code delegates belongs to the turn the code started in, not to whatever runs at the call."""
    from agent.v2.tools.run_code import run_code_detachable
    from agent_runtime.actor import actors

    ws = MockWebSocketManager()
    monkeypatch.setattr("utils.websocket.ws_manager", ws)
    bash = SimpleNamespace(handler=AsyncMock(return_value="ran"))
    sent = _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "uname -s && echo one"}')]),
        LLMResponse(content="Never asked for."),
    ])
    async with db_session() as session:
        chat = Chat(name="Left running")
        session.add(chat)
        await session.commit()
    actor = actors.get("default", chat.id)
    actor.turn = SimpleNamespace()  # the turn the code starts in
    try:
        async with db_session() as session:
            run = asyncio.create_task(run_code_detachable(
                "import asyncio\nawait asyncio.sleep(0.3)\nprint('RESULT:', await stimma.delegate('check'))",
                session=session, chat_id=chat.id, workspace_dir=tmp_path))
            await asyncio.sleep(0.1)
            actor.turn = None  # that turn ended; no other runs
            output = await asyncio.wait_for(run, 10)
    finally:
        actor.turn = None
        await actors.forget("default", chat.id)
    assert "RESULT: Subagent was interrupted." in output
    assert sent == [], "no model request after its turn ended"
    assert await _code_card(db_session, chat.id) == (None, None)
    bash.handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stop", "delete"])
async def test_stop_or_deleting_the_chat_ends_a_card_inside_code(db_session, tmp_path, monkeypatch, how):
    from datetime import datetime

    from routes.chats import HITLResponseRequest, _cancel_chat_work, apply_human_response, stop_agent_execution

    ws = MockWebSocketManager()
    monkeypatch.setattr("utils.websocket.ws_manager", ws)
    monkeypatch.setattr("routes.chats.ws_manager", ws)
    bash = SimpleNamespace(handler=AsyncMock(return_value="ran"))
    _delegate_fakes(monkeypatch, {"bash": bash}, [
        LLMResponse(tool_calls=[ToolCall(id="a", name="bash", arguments='{"command": "uname -s && echo one"}')]),
        LLMResponse(content="Never asked for."),
    ])
    async with db_session() as session:
        chat = Chat(name="Ended card")
        session.add(chat)
        await session.commit()
    async with db_session() as session:
        task = asyncio.create_task(delegate._run_delegate_loop(
            task="Check the shell", context=None, specialist=None, max_turns=3, session=session,
            chat_id=chat.id, workspace_dir=str(tmp_path), project_workspace_dir=None,
            interrupt_checker=lambda: False, parent_item_id=None, ws_manager=None, approvals="wait",
        ))
        async with asyncio.timeout(10):
            while (await _code_card(db_session, chat.id))[0] is None:
                await asyncio.sleep(0.05)
        card, _ = await _code_card(db_session, chat.id)
        async with db_session() as other:
            if how == "stop":
                await stop_agent_execution(chat.id, None, other)
            else:
                row = await other.get(Chat, chat.id)
                row.deleted_at = datetime.utcnow()
                await _cancel_chat_work(other, [chat.id], row.deleted_at)
                await other.commit()
        result, _ = await asyncio.wait_for(task, 10)
    assert result == "Subagent was interrupted."
    bash.handler.assert_not_awaited()
    card, _ = await _code_card(db_session, chat.id)
    assert json.loads(card.item_metadata).get("closed") is True
    # A late Allow answers nothing: a closed card is a no-op, a deleted chat's cards are gone.
    async with db_session() as session:
        late = HITLResponseRequest(approved=True, scope="once", request_item_id=card.id)
        if how == "stop":
            assert await apply_human_response(chat.id, late, session, wait=False) == {"success": True}
        else:
            with pytest.raises(HTTPException) as refused:
                await apply_human_response(chat.id, late, session, wait=False)
            assert refused.value.status_code == 404
    bash.handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_waiting_for_a_resumed_turn_does_not_hold_other_answers(db_session, monkeypatch):
    """An outside job waits for the turn its answer starts; the chat's next answer isn't held behind it."""
    from agent_runtime import chats as runtime_chats
    from routes.chats import HITLResponseRequest, apply_human_response

    ws = MockWebSocketManager()
    monkeypatch.setattr("routes.chats.ws_manager", ws)
    turn_done = asyncio.Event()
    answered = []

    async def open_pause_for(session, chat_id, tool_use_id):
        return SimpleNamespace(tool_use_id=tool_use_id)

    async def answer(session, ws_manager, chat, pause, request_item_id, response):
        answered.append(pause.tool_use_id)

    async def wait_idle(chat_id, profile_id=None):
        await turn_done.wait()

    monkeypatch.setattr(runtime_chats, "open_pause_for", open_pause_for)
    monkeypatch.setattr(runtime_chats, "answer", answer)
    monkeypatch.setattr(runtime_chats, "wait_idle", wait_idle)
    async with db_session() as session:
        chat = Chat(name="Two answers")
        session.add(chat)
        await session.commit()
        first = await _add_request(session, chat.id, {"type": "ask_user", "prompt": "One?", "tool_call_id": "t1"})
        second = await _add_request(session, chat.id, {"type": "ask_user", "prompt": "Two?", "tool_call_id": "t2"})
    async with db_session() as job_session, db_session() as user_session:
        job = asyncio.create_task(apply_human_response(chat.id, HITLResponseRequest(
            answer="one", request_item_id=first.id), job_session, wait=True))
        await asyncio.sleep(0.1)
        await asyncio.wait_for(apply_human_response(chat.id, HITLResponseRequest(
            answer="two", request_item_id=second.id), user_session, wait=False), 2)
        assert answered == ["t1", "t2"] and not job.done()
        turn_done.set()
        assert await asyncio.wait_for(job, 2) == {"success": True}
