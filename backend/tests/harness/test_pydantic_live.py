"""The in-process driver on a real model: a few turns, to see it behave.

Skipped unless a model is named:

    STIMMA_TEST_LIVE_MODEL_URL   an OpenAI-compatible base URL (".../v1")
    STIMMA_TEST_LIVE_MODEL       the model id the server knows
    STIMMA_TEST_LIVE_KIND        connection kind (default "local"; "openrouter" for OpenRouter)
    STIMMA_TEST_LIVE_KEY_ENV     the name of the variable that holds the key, if any
    STIMMA_TEST_LIVE_THINKING    "on" to let a local model think (default off)
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

URL = os.environ.get("STIMMA_TEST_LIVE_MODEL_URL")
MODEL = os.environ.get("STIMMA_TEST_LIVE_MODEL")

pytestmark = [
    pytest.mark.skipif(not (URL and MODEL), reason="no live model named (STIMMA_TEST_LIVE_MODEL_URL, _MODEL)"),
    pytest.mark.asyncio(loop_scope="module"),
]


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int) -> list[dict]:
        return [d for e, d in self.items if e == event and d.get("chat_id") == chat_id]

    async def wait(self, predicate, timeout: float) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


@pytest.fixture(scope="module")
def live_provider(test_app):
    from config import LLMProviderConfig, LLMProviderModelConfig, LLMReasoningConfig, get_settings

    kind = os.environ.get("STIMMA_TEST_LIVE_KIND", "local")
    key_env = os.environ.get("STIMMA_TEST_LIVE_KEY_ENV")
    thinking = os.environ.get("STIMMA_TEST_LIVE_THINKING") == "on"
    reasoning = LLMReasoningConfig()
    if kind == "local":
        reasoning = LLMReasoningConfig(mode="optional", levels=["off", "on"], default="on" if thinking else "off",
                                       quick_task="off", control="enable_thinking",
                                       wire_levels={"off": False, "on": True})
    model = LLMProviderModelConfig(id=f"live:{MODEL}", model_id=MODEL, name=MODEL, max_context_tokens=64_000,
                                   content_policy_enabled=False, reasoning=reasoning)
    entry = LLMProviderConfig(id="live", kind=kind, name="Live", base_url=URL,
                              api_key=os.environ.get(key_env) if key_env else None, models=[model])
    settings = get_settings()
    settings.llm_providers = [p for p in settings.llm_providers if p.id != "live"] + [entry]
    yield entry
    settings.llm_providers = [p for p in settings.llm_providers if p.id != "live"]


@pytest_asyncio.fixture(loop_scope="module")
async def events(monkeypatch):
    from utils.websocket import ws_manager

    recorder = Events()
    monkeypatch.setattr(ws_manager, "broadcast", recorder.broadcast)
    return recorder


@pytest_asyncio.fixture(loop_scope="module")
async def chat(db_session, live_provider):
    from agent_runtime.actor import actors
    from database import Chat

    async with db_session() as session:
        row = Chat(name="Live check", model_slug=live_provider.models[0].id)
        session.add(row)
        await session.commit()
        chat_id = row.id
    yield chat_id
    await actors.forget("default", chat_id)


async def turn(client, events, chat_id: int, text: str, count: int) -> str:
    response = await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": text})
    assert response.status_code == 200, response.text
    await events.wait(lambda: len(events.of("agent_stopped", chat_id)) >= count, 240)
    stopped = events.of("agent_stopped", chat_id)[-1]
    errors = [d["item"] for d in events.of("chat_item_created", chat_id) if d["item"].get("item_type") == "error"]
    assert stopped["reason"] == "completed", (stopped, errors)
    texts = [d["item"]["message_text"] for d in events.of("chat_item_created", chat_id)
             if d["item"].get("item_type") == "assistant_message" and d["item"].get("message_text")]
    return texts[-1] if texts else ""


async def test_live_model_answers_uses_tools_and_keeps_the_thread(client, db_session, chat, events):
    from agent.v2.workspace import get_workspace_dir
    from database import ChatItem, RuntimeJob

    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "alpha.txt").write_text("The first code word is MARIGOLD.\n")
    (workspace / "beta.txt").write_text("The second code word is PERIWINKLE.\n")

    reply = await turn(client, events, chat, "Reply with one short sentence: what is two plus three?", 1)
    assert "5" in reply or "five" in reply.lower(), reply

    reply = await turn(client, events, chat, "Read alpha.txt and beta.txt in my workspace with your file tools, "
                       "then tell me both code words.", 2)
    assert "MARIGOLD" in reply.upper() and "PERIWINKLE" in reply.upper(), reply
    async with db_session() as session:
        jobs = (await session.execute(select(RuntimeJob).where(RuntimeJob.chat_id == chat))).scalars().all()
        assert any(j.tool_name in ("read_file", "bash", "grep", "glob", "run_code") for j in jobs), \
            [j.tool_name for j in jobs]

    reply = await turn(client, events, chat, "Which code word came first? Answer with just the word.", 3)
    assert "MARIGOLD" in reply.upper(), reply
    async with db_session() as session:
        errors = (await session.execute(select(ChatItem).where(ChatItem.chat_id == chat,
                                                                ChatItem.item_type == "error"))).scalars().all()
        assert not errors, [e.message_text for e in errors]
    print("LIVE USAGE:", events.of("llm_usage", chat)[-1])
