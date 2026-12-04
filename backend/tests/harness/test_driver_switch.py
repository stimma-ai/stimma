"""Switching a chat between Claude Code and an in-process model, mid-chat.

The chat's actor closes one driver and starts the other; the conversation
carries over (seeded into Claude Code from the chat items; rebuilt from them
for the in-process driver), and nothing already done runs again. Skips
without a claude binary.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from agent_runtime.testing.fake_model import Reply, ToolCall, new_canary
from claude_probe import claude_cli
from test_claude_runtime import (  # noqa: F401 - fixtures
    SLUG as CLAUDE_SLUG,
    claude_plan,
    clean_environment,
    endpoint_port,
    events,
    fake,
    fake_server,
    items,
    jobs,
    q,
    sandbox,
    send,
    turn_ends,
)
from test_pydantic_runtime import providers  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.skipif(claude_cli() is None,
                       reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)"),
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest_asyncio.fixture(loop_scope="module")
async def chat(db_session, claude_plan, providers, endpoint_port):
    from agent_runtime.actor import actors
    from database import Chat

    async with db_session() as session:
        row = Chat(name="Switch check", model_slug=CLAUDE_SLUG)
        session.add(row)
        await session.commit()
        chat_id = row.id
    yield chat_id
    await actors.forget("default", chat_id)


async def set_model(db_session, chat_id: int, slug: str) -> None:
    from database import Chat

    async with db_session() as session:
        chat = await session.get(Chat, chat_id)
        chat.model_slug = slug
        await session.commit()


def assistant_texts(events, chat_id: int) -> list[str]:
    return [d["item"]["message_text"] for d in events.of("chat_item_created", chat_id)
            if d["item"].get("item_type") == "assistant_message" and d["item"].get("message_text")]


async def test_claude_to_local_and_back_keeps_the_conversation(client, db_session, chat, providers, events, fake):
    from agent_runtime.actor import actors
    from agent_runtime.drivers.claude import ClaudeSession
    from agent_runtime.drivers.pydantic_ai import PydanticSession

    first, second = new_canary("claude-turn"), new_canary("local-turn")
    fake.script(Reply(tool_calls=[ToolCall(q("glob"), {"pattern": "*"})]), Reply(text=f"Claude noted {first}."))
    await send(client, chat, f"remember {first}")
    await turn_ends(events, chat)
    assert isinstance(actors.existing("default", chat).session, ClaudeSession)

    await set_model(db_session, chat, providers["chat"].models[0].id)
    fake.script(Reply(text=f"Local noted {second}."))
    await send(client, chat, f"and remember {second}")
    await turn_ends(events, chat, 2)
    assert isinstance(actors.existing("default", chat).session, PydanticSession)
    local = fake.main_requests()[-1]
    assert local.api == "chat" and first in local.raw, "the Claude turn is in the rebuilt history"
    assert sum(1 for j in await jobs(db_session, chat) if j.tool_name == "glob") == 1

    await set_model(db_session, chat, CLAUDE_SLUG)
    fake.script(Reply(text="Back on Claude."))
    await send(client, chat, "what did I ask you to remember?")
    await turn_ends(events, chat, 3)
    assert isinstance(actors.existing("default", chat).session, ClaudeSession)
    back = fake.main_requests()[-1]
    assert back.api == "anthropic" and first in back.raw and second in back.raw, "seeded with both turns"
    assert assistant_texts(events, chat)[-1] == "Back on Claude."
    assert sum(1 for j in await jobs(db_session, chat) if j.tool_name == "glob") == 1
    assert not [i for i in await items(db_session, chat, "error")]
