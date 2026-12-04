"""Regression test for the agent package wrapper dropping artifact_context.

routes/chats.py and outside starts call agent.run_agent (the package wrapper
in agent/__init__.py). Every chat runs through its runtime actor, so the
wrapper must hand artifact_context (and the selected media) to the outside
turn it starts — a prior version of the wrapper didn't forward it, so every
chat message errored with a TypeError before the turn started. Fixture-based
tests that spy on turn starts sit above this wrapper and can't catch that
class of bug.
"""

from unittest.mock import AsyncMock

import pytest

import agent


@pytest.fixture
def outside_turn(monkeypatch):
    from agent_runtime import chats as runtime_chats

    start = AsyncMock()
    monkeypatch.setattr(runtime_chats, "is_runtime_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(runtime_chats, "start_outside_turn", start)
    return start


@pytest.mark.asyncio
async def test_run_agent_wrapper_forwards_artifact_context_to_the_turn(outside_turn):
    chat = object()
    artifact_context = {"asset_id": 1, "revision_id": 2, "revision_number": 1}

    await agent.run_agent(
        chat,
        "hello",
        session=None,
        ws_manager=None,
        selected_media_ids=[7],
        artifact_context=artifact_context,
    )

    outside_turn.assert_awaited_once()
    _, kwargs = outside_turn.call_args
    assert kwargs.get("artifact_context") == artifact_context
    assert kwargs.get("media_ids") == [7]


@pytest.mark.asyncio
async def test_run_agent_wrapper_forwards_none_artifact_context_by_default(outside_turn):
    chat = object()
    await agent.run_agent(chat, "hello", session=None, ws_manager=None)

    outside_turn.assert_awaited_once()
    _, kwargs = outside_turn.call_args
    assert kwargs.get("artifact_context") is None
