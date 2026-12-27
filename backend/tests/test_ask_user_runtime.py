"""A question to the user: what it's about is shown, and the open card survives reopening the chat."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from database import Chat, ChatItem

SCRIPT = "Okay, let's talk about it.\n\nPeople stare. I stare back."


async def _ask(db_session, args: dict, said: tuple[str, str] | None = None) -> int:
    from agent.v2.workspace import get_workspace_dir
    from agent_runtime import admission, dispatch
    from agent_runtime.mcp.grants import grants

    async with db_session() as session:
        chat = Chat(name="Asks")
        session.add(chat)
        await session.commit()
        chat_id = chat.id
        if said is not None:
            session.add(ChatItem(chat_id=chat_id, item_type=said[0], message_text=said[1]))
            await session.commit()
    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    _, grant = grants.issue_chat(profile_id="default", chat_id=chat_id, workspace_dir=str(workspace),
                                 tool_scope="agent")
    try:
        receipt = await dispatch.call(grant, "toolu_ask", "ask_user", args)
        assert not receipt.is_error
    finally:
        grants.revoke_chat("default", chat_id)
        admission.forget(grant.chat_key)
    return chat_id


async def _items(db_session, chat_id: int) -> list[ChatItem]:
    async with db_session() as session:
        return list((await session.execute(select(ChatItem).where(ChatItem.chat_id == chat_id)
                                           .order_by(ChatItem.id))).scalars())


async def test_what_a_question_is_about_is_a_message_above_it(db_session):
    chat_id = await _ask(db_session, {"question": "Go ahead as written?", "content": f"\n{SCRIPT}\n",
                                      "options": [{"label": "Go ahead", "description": "Make it."}]})
    message, call, card = await _items(db_session, chat_id)
    assert (message.item_type, message.message_text) == ("assistant_message", SCRIPT)
    assert call.item_type == "tool_call"
    assert card.item_type == "hitl_request" and json.loads(card.item_metadata)["prompt"] == "Go ahead as written?"


@pytest.mark.parametrize("extra", [{}, {"content": ""}, {"content": "  "}, {"content": None}])
async def test_a_plain_question_adds_no_message(db_session, extra):
    chat_id = await _ask(db_session, {"question": "Square or wide?", **extra})
    assert [i.item_type for i in await _items(db_session, chat_id)] == ["tool_call", "hitl_request"]


@pytest.mark.parametrize("said,messages", [
    (("assistant_message", "Here's the script:\n\n> **Okay, let's talk about it.**\n>\n> People stare. I stare back."), 1),
    (("assistant_message", "Here's the script."), 2),
    (("assistant_message", SCRIPT.replace("stare back.", "stare back!")), 2),
    (("assistant_message", SCRIPT.replace("I stare", "Istare")), 2),
    (("assistant_message", f"Not{SCRIPT}"), 2),
    (("user_message", SCRIPT), 2),
])
async def test_text_the_agent_just_wrote_is_not_shown_twice(db_session, said, messages):
    chat_id = await _ask(db_session, {"question": "Go ahead?", "content": SCRIPT}, said)
    types = [i.item_type for i in await _items(db_session, chat_id)]
    assert len(types) == messages + 2 and types[-2:] == ["tool_call", "hitl_request"]


async def test_reopening_the_chat_leaves_an_open_question_open(client, db_session):
    chat_id = await _ask(db_session, {"question": "Square or wide?"})
    status = (await client.get(f"/api/chats/{chat_id}/plan-status")).json()
    assert (status["status"], status["hitl_paused"], status["is_stale"]) == ("paused", True, False)
    assert [i.item_type for i in await _items(db_session, chat_id)] == ["tool_call", "hitl_request"]


async def test_the_message_is_left_out_of_replay_and_the_script_stays_in_the_call(db_session):
    from agent.v2.conversation import _items_to_messages

    chat_id = await _ask(db_session, {"question": "Go ahead?", "content": SCRIPT})
    message, call, _ = await _items(db_session, chat_id)
    replayed = _items_to_messages([message, call], "system")
    assert [m["role"] for m in replayed if m["role"] == "assistant"] == ["assistant"]
    asked = next(m for m in replayed if m.get("tool_calls"))
    assert json.loads(asked["tool_calls"][0]["function"]["arguments"])["content"] == SCRIPT


async def test_text_only_a_delegated_task_wrote_is_still_shown(db_session):
    from agent_runtime.admission import _already_shown

    async with db_session() as session:
        chat = Chat(name="Delegates")
        session.add(chat)
        await session.flush()
        parent = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name="delegate", tool_call_id="toolu_d")
        session.add(parent)
        await session.flush()
        session.add(ChatItem(chat_id=chat.id, item_type="assistant_message", message_text=SCRIPT,
                             parent_item_id=parent.id))
        await session.commit()
        assert not await _already_shown(session, chat.id, SCRIPT)


async def test_a_branch_made_at_the_script_still_tells_the_model_about_it(db_session):
    from agent.v2.conversation import _items_to_messages

    chat_id = await _ask(db_session, {"question": "Go ahead?", "content": SCRIPT})
    message = (await _items(db_session, chat_id))[0]
    assert _items_to_messages([message], "system")[-1] == {"role": "assistant", "content": SCRIPT}


async def test_a_call_without_an_id_leaves_ordinary_replies_in_replay():
    from agent.v2.conversation import _items_to_messages

    items = [ChatItem(id=1, item_type="assistant_message", message_text="Hello."),
             ChatItem(id=2, item_type="tool_call", tool_name="bash", tool_args="{}")]
    assert "Hello." in [m.get("content") for m in _items_to_messages(items, "system")]


@pytest.mark.parametrize("how", ["tail", "card", "clear", "clear, card already gone"])
async def test_deleting_an_open_question_ends_its_pause(client, db_session, how):
    chat_id = await _ask(db_session, {"question": "Go ahead?", "content": SCRIPT})
    message, _, card = await _items(db_session, chat_id)
    if how == "tail":
        response = await client.post(f"/api/chats/{chat_id}/items/{message.id}/delete-from-here")
    elif how == "card":
        response = await client.delete(f"/api/chats/items/{card.id}")
    else:
        if how != "clear":
            async with db_session() as session:
                await session.delete(await session.get(ChatItem, card.id))
                await session.commit()
        response = await client.post(f"/api/chats/{chat_id}/clear")
    assert response.status_code == 200, response.text
    status = (await client.get(f"/api/chats/{chat_id}/plan-status")).json()
    assert (status["has_plan"], status["hitl_paused"]) == (False, False)


async def test_answering_a_question_an_earlier_version_marked_failed_replaces_the_failure(client, db_session,
                                                                                          monkeypatch):
    from agent_runtime import chats

    monkeypatch.setattr(chats, "signal", lambda *a, **k: None)
    chat_id = await _ask(db_session, {"question": "Go ahead?"})
    async with db_session() as session:
        session.add(ChatItem(chat_id=chat_id, item_type="tool_result", tool_call_id="toolu_ask",
                             tool_result=json.dumps({"error": "The previous operation ended."})))
        await session.commit()
    card = next(i for i in await _items(db_session, chat_id) if i.item_type == "hitl_request")
    response = await client.post(f"/api/chats/{chat_id}/human-response",
                                 json={"answer": "Go ahead", "request_item_id": card.id})
    assert response.status_code == 200, response.text
    results = [i.tool_result for i in await _items(db_session, chat_id) if i.item_type == "tool_result"]
    assert results == ["The user answered: Go ahead"]
