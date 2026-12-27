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
    assert call.item_type == "tool_call" and "content" not in json.loads(call.tool_args)
    assert card.item_type == "hitl_request" and json.loads(card.item_metadata)["prompt"] == "Go ahead as written?"


@pytest.mark.parametrize("extra", [{}, {"content": ""}, {"content": "  "}, {"content": None}])
async def test_a_plain_question_adds_no_message(db_session, extra):
    chat_id = await _ask(db_session, {"question": "Square or wide?", **extra})
    assert [i.item_type for i in await _items(db_session, chat_id)] == ["tool_call", "hitl_request"]


@pytest.mark.parametrize("said,messages", [
    (("assistant_message", "Here's the script:\n\n> **Okay, let's talk about it.**\n>\n> People stare. I stare back."), 1),
    (("assistant_message", "Here's the script."), 2),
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
