"""A chosen model that can't run ends the turn with its own one-sentence message."""
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from agent.v2 import service
from database import Chat, ChatItem
from llm_resolver import LLMUnavailableError
from tests.helpers.ws import MockWebSocketManager


@pytest.mark.asyncio
async def test_unavailable_model_reports_its_message(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr("telemetry.get_telemetry_client", lambda: Mock())
    monkeypatch.setattr(service, "get_workspace_dir", lambda *args: tmp_path)
    monkeypatch.setattr(service, "get_project_workspace", lambda *args: None)
    monkeypatch.setattr(service, "_raise_if_interrupted", lambda *args: None)
    message = "Chatting through your Claude plan isn't available in this version yet; choose another model."

    async def unavailable(*args, **kwargs):
        raise LLMUnavailableError(message, code="llm_plan_not_ready")

    monkeypatch.setattr(service, "_run_agentic_loop", unavailable)
    async with db_session() as session:
        chat = Chat(name="Plan model")
        session.add(chat)
        await session.commit()
        ws = MockWebSocketManager()
        await service.run_agent(chat, "Hello", session, ws)

        [error] = (await session.scalars(select(ChatItem).where(
            ChatItem.chat_id == chat.id, ChatItem.item_type == "error",
        ))).all()
        metadata = json.loads(error.item_metadata)
        assert error.message_text == message
        assert metadata["error_summary"] == message and metadata["error_type"] == "llm_plan_not_ready"
        assert ws.get_broadcasts("agent_stopped")[-1][1]["reason"] == "error"
        assert not service.is_execution_active(chat.id)
