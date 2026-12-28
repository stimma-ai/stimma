"""Which chats are waiting for the user, as every client hears it."""
import asyncio
import json

import pytest

import utils.websocket as ws_module
from agent.v2 import tool_permission_gate as gate
from core.profile_context import ProfileScope
from database import Chat, ChatItem, RuntimePause


@pytest.fixture
def sent(monkeypatch):
    """The lists broadcast to clients, with everything else running for real."""
    lists = []
    real = ws_module.build_frame

    def record(event, data):
        if event == "chats_waiting":
            assert data["profile_id"] == "default"
            lists.append(data["chat_ids"])
        return real(event, data)

    monkeypatch.setattr(ws_module, "build_frame", record)
    # Broadcasts are skipped with nobody connected.
    monkeypatch.setattr(ws_module.ws_manager, "_clients", _Clients())
    return lists


class _Clients(dict):
    def __bool__(self):
        return True


async def _chat(client) -> int:
    return (await client.post("/api/chats", json={})).json()["id"]


async def _waiting(client) -> list[int]:
    return (await client.get("/api/chats/agent/running")).json()["waiting"]


async def _next(sent) -> list[int]:
    for _ in range(300):
        if sent:
            await asyncio.sleep(0.15)  # anything else it set off
            last = sent[-1]
            sent.clear()
            return last
        await asyncio.sleep(0.01)
    raise AssertionError("nothing was broadcast")


async def _ask(db_session, chat_id, call_id="call-1") -> int:
    """A question the chat paused on, as admission.record_pause leaves it."""
    async with db_session() as session:
        item = ChatItem(chat_id=chat_id, item_type="hitl_request", item_metadata=json.dumps(
            {"type": "ask_user", "prompt": "Which one?", "tool_call_id": call_id}))
        session.add_all([item, RuntimePause(
            chat_id=chat_id, kind="ask_user", tool_use_id=call_id, tool_name="ask_user",
            args_json=json.dumps({"question": "Which one?"}), args_hash="x", state="open")])
        await session.commit()
        data = {"chat_id": chat_id, "item": item.to_dict()}
    await ws_module.ws_manager.broadcast("chat_item_created", data, profile_id="default")
    return data["item"]["id"]


@pytest.mark.asyncio
async def test_a_question_waits_until_answered(client, db_session, sent, monkeypatch):
    monkeypatch.setattr("agent_runtime.chats.signal", lambda *a, **k: None)
    chat_id = await _chat(client)
    assert chat_id not in await _waiting(client)
    card = await _ask(db_session, chat_id)
    assert chat_id in await _next(sent)
    assert chat_id in await _waiting(client)

    response = await client.post(f"/api/chats/{chat_id}/human-response?wait=false",
                                 json={"answer": "the left one", "request_item_id": card})
    assert response.status_code == 200, response.text
    assert chat_id not in await _next(sent)
    assert chat_id not in await _waiting(client)


@pytest.mark.asyncio
async def test_deleting_the_chat_ends_the_wait(client, db_session, sent):
    chat_id = await _chat(client)
    await _ask(db_session, chat_id)
    assert chat_id in await _next(sent)
    assert (await client.delete(f"/api/chats/{chat_id}")).status_code == 200
    assert chat_id not in await _next(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["answered", "stopped"])
async def test_a_permission_card_inside_code(client, db_session, sent, monkeypatch, ending):
    async def ask(*args):
        return "ask"

    monkeypatch.setattr(gate, "_configured_decision", ask)
    chat_id = await _chat(client)
    with ProfileScope("default"):
        call = asyncio.create_task(gate.ensure_tool_permission(
            chat_id=chat_id, tool_id="p:tool", kwargs={}, run_cache={}, session_maker=db_session))
    assert chat_id in await _next(sent)
    assert chat_id in await _waiting(client)

    if ending == "answered":
        response = await client.post(f"/api/chats/{chat_id}/human-response", json={"approved": True})
        assert response.status_code == 200, response.text
        await call
    else:
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert chat_id not in await _next(sent)
    assert chat_id not in await _waiting(client)


@pytest.mark.asyncio
async def test_a_pause_saved_by_an_earlier_version(client, db_session):
    chat_id = await _chat(client)
    async with db_session() as session:
        chat = await session.get(Chat, chat_id)
        chat.generation_settings = json.dumps({"_v2_ask_pending": {"tool_call_id": "c"}})
        session.add(ChatItem(chat_id=chat_id, item_type="hitl_request", item_metadata="{}"))
        await session.commit()
    assert chat_id in await _waiting(client)
    async with db_session() as session:
        session.add(ChatItem(chat_id=chat_id, item_type="hitl_response", item_metadata="{}"))
        await session.commit()
    assert chat_id not in await _waiting(client)
