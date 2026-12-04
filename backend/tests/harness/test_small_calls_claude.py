"""A small call on a Claude plan: real Claude Code, scripted fake model, the real title code.

Layer 2. A chat's title on a Claude plan's Fast model is one short Claude Code
session started through the allowlisted launch path. The plan connection
declares the fake model's address and a dummy key (as an enterprise gateway
would), so no account is involved. Skips without a claude binary.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from agent_runtime.testing.fake_model import FakeModelServer, Reply
from claude_probe import FAKE_API_KEY, claude_cli, note

pytestmark = [
    pytest.mark.skipif(claude_cli() is None,
                       reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)"),
    pytest.mark.asyncio(loop_scope="module"),
]

PROVIDER_ID = "claude-small-test"
MODEL_ID = "claude-haiku-5-5"
SLUG = f"{PROVIDER_ID}:{MODEL_ID}"
TITLE = "Golden Retriever Beach"


def _is_title(request) -> bool:
    return request.api == "anthropic" and "descriptive title" in request.raw


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            monkeypatch.delenv(key, raising=False)
    # Planted in Stimma's own environment: must never reach Claude Code or the model.
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-canary: CANARY-header")


@pytest.fixture(scope="module")
def fake_server():
    with FakeModelServer(main_filter=_is_title, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture
def sandbox():
    root = Path(tempfile.mkdtemp(prefix="claude-small-"))
    for name in ("home", "config"):
        (root / name).mkdir()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def claude_plan(test_app, fake_server, sandbox, monkeypatch):
    """A Claude plan connection that declares the fake model, its Haiku in the Fast slot."""
    import llm_resolver
    from ai_connections import picker
    from ai_connections.base import Model
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Located
    from config import LLMProviderConfig, get_settings

    settings = get_settings()
    model = picker.model_config("claude", PROVIDER_ID, Model(id=MODEL_ID, name="Haiku 5.5", series="haiku"))
    entry = LLMProviderConfig(id=PROVIDER_ID, kind="claude", name="Claude", base_url="plan://claude", models=[model],
                              env={"ANTHROPIC_BASE_URL": fake_server.base_url, "ANTHROPIC_API_KEY": FAKE_API_KEY,
                                   "HOME": str(sandbox / "home"), "CLAUDE_CONFIG_DIR": str(sandbox / "config")})
    monkeypatch.setattr(settings, "llm_providers", [p for p in settings.llm_providers if p.id != PROVIDER_ID] + [entry])

    async def locate():
        return Located(path=Path(claude_cli()), source="own")

    async def fast_slot(role, project_id=None, **kwargs):
        return SLUG

    monkeypatch.setattr(claude, "locate", locate)
    monkeypatch.setattr(llm_resolver, "resolve_role_model_slug", fast_slot)
    yield entry


async def test_a_chat_title_is_one_claude_code_session(db_session, claude_plan, fake_server, sandbox):
    from agent_runtime import small_calls
    from database import Chat
    from routes.chats import auto_name_chat

    fake_server.clear_script()
    fake_server.script(Reply(text=TITLE))
    async with db_session() as session:
        chat = Chat(name="Untitled")
        session.add(chat)
        await session.commit()
        chat_id = chat.id

    began = time.monotonic()
    await auto_name_chat(chat_id, "a golden retriever running on a beach at sunset", "default")
    elapsed = time.monotonic() - began
    await small_calls.drain()

    async with db_session() as session:
        assert (await session.get(Chat, chat_id)).name == TITLE

    titles = fake_server.main_requests()
    assert len(titles) == 1, [r.raw[:200] for r in fake_server.requests]
    request = titles[0]
    assert request.model == MODEL_ID
    assert request.tool_names() == [], "Claude Code's own tools are off; nothing else is offered"
    system = request.body.get("system")
    system_text = system if isinstance(system, str) else " ".join(b.get("text", "") for b in system or [])
    assert "descriptive title" in system_text
    assert "golden retriever running on a beach" in request.raw
    # One model request: the session has a name, so Claude Code doesn't spend another naming it.
    assert [r.main for r in fake_server.model_requests()] == [True]
    assert all("CANARY" not in value for r in fake_server.requests for value in r.headers.values())
    assert not list((sandbox / "config").rglob("*.jsonl")), "no session persistence"
    note(f"small call (title) on real Claude Code: {elapsed:.2f}s end to end, requests: "
         + ", ".join(f"{r.method} {r.path} ({r.api}, main={r.main}, max_tokens="
                     f"{r.body.get('max_tokens') if isinstance(r.body, dict) else None})" for r in fake_server.requests))


async def test_where_a_small_calls_time_goes(claude_plan, fake_server):
    """Start (Claude Code up and initialized) against model time, over a few calls; printed with -s."""
    import llm_resolver
    from agent_runtime import small_calls
    from llm import llm_completion

    config = await llm_resolver.get_effective_llm_config("quick_task")
    assert (config.provider_kind, config.model) == ("claude", MODEL_ID)
    fake_server.clear_script()
    rows = []
    for i in range(3):
        fake_server.script(Reply(text=f'{{"n": {i}}}'))
        response = await llm_completion(config, [
            {"role": "system", "content": "Give a descriptive title as JSON."},
            {"role": "user", "content": f"Return JSON with n = {i}."}])
        assert response.content == f'{{"n": {i}}}'
        rows.append(response.timings)
    await small_calls.drain()
    for row in rows:
        assert row["start_ms"] > 0 and row["model_ms"] > 0 and row["total_ms"] >= row["start_ms"]
    note("small call timings on real Claude Code (fake model): " + "; ".join(
        f"start {r['start_ms']} ms, model {r['model_ms']} ms, total {r['total_ms']} ms" for r in rows))
