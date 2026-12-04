"""The chat runtime on Claude: real Claude Code, scripted fake model, real chat routes.

Layer 2. A chat whose Agent model is a Claude plan model runs through the
runtime: the message route queues the input, the chat's actor starts Claude
Code through the allowlisted launch path, Claude Code calls Stimma's tools
over the stateful MCP endpoint (served here on a local port), and the turn
lands as ordinary chat items. The plan connection declares the fake model's
address and a dummy key, the way an enterprise gateway would, so no account
is involved. Skips without a claude binary.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools, new_canary
from claude_probe import FAKE_API_KEY, claude_cli

pytestmark = [
    pytest.mark.skipif(claude_cli() is None,
                       reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)"),
    # The endpoint's server runs on the module's loop; the tests must share it.
    pytest.mark.asyncio(loop_scope="module"),
]

PROVIDER_ID = "claude-plan-test"
MODEL_ID = "claude-opus-5-5"
SLUG = f"{PROVIDER_ID}:{MODEL_ID}"


def q(name: str) -> str:
    return f"mcp__stimma__{name}"


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int) -> list[dict]:
        return [d for e, d in self.items if e == event and d.get("chat_id") == chat_id]

    async def wait(self, predicate, timeout: float = 60.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="module")
async def endpoint_port(test_app):
    """The real agent MCP endpoint on a local port, on the test's own event loop."""
    import uvicorn
    from sse_starlette.sse import AppStatus
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from agent_runtime.mcp.endpoint import endpoint
    from core.listener import set_port

    AppStatus.should_exit_event = None

    @asynccontextmanager
    async def lifespan(app):
        async with endpoint.lifespan():
            yield

    app = Starlette(routes=[Mount("/agent-mcp", app=endpoint)], lifespan=lifespan)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.02)
    set_port(port)
    yield port
    server.should_exit = True
    await asyncio.wait_for(task, 10)
    sock.close()


@pytest.fixture(scope="module")
def fake():
    with FakeModelServer(main_filter=has_tools, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture(scope="module")
def sandbox():
    root = Path(tempfile.mkdtemp(prefix="claude-runtime-"))
    (root / "home").mkdir()
    (root / "config").mkdir()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module")
def claude_plan(test_app, fake, sandbox):
    """A Claude plan connection that declares the fake model, and the Claude Code to run."""
    from ai_connections import picker
    from ai_connections.base import Model
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Located
    from config import LLMProviderConfig, get_settings

    settings = get_settings()
    model = picker.model_config("claude", PROVIDER_ID, Model(id=MODEL_ID, name="Opus 5.5", series="opus",
                                                             efforts=["low", "medium", "high"]))
    entry = LLMProviderConfig(id=PROVIDER_ID, kind="claude", name="Claude", base_url="plan://claude", models=[model],
                              env={"ANTHROPIC_BASE_URL": fake.base_url, "ANTHROPIC_API_KEY": FAKE_API_KEY,
                                   "HOME": str(sandbox / "home"), "CLAUDE_CONFIG_DIR": str(sandbox / "config")})
    settings.llm_providers = [p for p in settings.llm_providers if p.id != PROVIDER_ID] + [entry]
    original = claude.locate

    async def locate():
        return Located(path=Path(claude_cli()), source="own")

    claude.locate = locate
    yield entry
    claude.locate = original
    settings.llm_providers = [p for p in settings.llm_providers if p.id != PROVIDER_ID]


@pytest_asyncio.fixture(loop_scope="module")
async def events(monkeypatch):
    from utils.websocket import ws_manager

    recorder = Events()
    monkeypatch.setattr(ws_manager, "broadcast", recorder.broadcast)
    return recorder


@pytest_asyncio.fixture(loop_scope="module")
async def chat(db_session, claude_plan, endpoint_port):
    from agent_runtime.actor import actors
    from database import Chat

    async with db_session() as session:
        row = Chat(name="Runtime check", model_slug=SLUG)
        session.add(row)
        await session.commit()
        chat_id = row.id
    yield chat_id
    await actors.forget("default", chat_id)


async def send(client, chat_id: int, text: str) -> dict:
    response = await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": text})
    assert response.status_code == 200, response.text
    return response.json()


async def items(db_session, chat_id: int, item_type: str | None = None):
    from database import ChatItem

    async with db_session() as session:
        query = select(ChatItem).where(ChatItem.chat_id == chat_id)
        if item_type:
            query = query.where(ChatItem.item_type == item_type)
        return list((await session.execute(query.order_by(ChatItem.id))).scalars().all())


async def turn_ends(events: Events, chat_id: int, count: int = 1, timeout: float = 90.0) -> list[dict]:
    await events.wait(lambda: len(events.of("agent_stopped", chat_id)) >= count, timeout)
    stopped = events.of("agent_stopped", chat_id)
    errors = [d["item"].get("item_metadata") for d in events.of("chat_item_created", chat_id)
              if d["item"].get("item_type") == "error"]
    if errors:
        from agent_runtime.mcp.endpoint import endpoint
        print("ERROR ITEMS:", errors, "ENDPOINT:", endpoint.events[-10:])
    return stopped


# ---------------------------------------------------------------------------


async def test_s01_plain_reply_and_every_tool_with_its_schema(client, db_session, chat, events, fake):
    from agent.v2.tools_registry import get_tools_schema

    before = len(fake.main_requests())
    fake.script(Reply(text="Hello from the runtime."))
    await send(client, chat, "hi there")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed", stopped
    replies = [i.message_text for i in await items(db_session, chat, "assistant_message")]
    assert replies == ["Hello from the runtime."]
    assert events.of("agent_started", chat)
    assert events.of("llm_usage", chat)

    request = fake.main_requests()[before]
    offered = {t["name"]: t for t in request.body["tools"]}
    expected = {f["function"]["name"]: f["function"] for f in get_tools_schema("agent")
                if f["function"]["name"] != "finish"}
    # Every tool arrives at turn 1 with its full schema (nothing deferred behind a search).
    # Claude Code adds one stub of its own; nothing else.
    assert set(offered) - {"DeferredToolPlaceholder"} == {q(n) for n in expected}, \
        sorted(set(offered) ^ {q(n) for n in expected})
    for name, function in expected.items():
        assert offered[q(name)]["input_schema"].get("properties") == function["parameters"].get("properties"), name
    assert "hi there" in request.user_texts()[-1]
    assert "<stimma-context v=1>" in request.raw


async def test_s02_tool_call_lands_as_items(client, db_session, chat, events, fake):
    from agent.v2.workspace import get_workspace_dir

    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("the secret word is teal\n")
    fake.script(Reply(tool_calls=[ToolCall(q("read_file"), {"file_path": "notes.txt"})]), Reply(text="It says teal."))
    await send(client, chat, "read notes.txt")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed"
    calls = await items(db_session, chat, "tool_call")
    results = await items(db_session, chat, "tool_result")
    assert [c.tool_name for c in calls] == ["read_file"]
    assert results and "teal" in results[0].tool_result
    assert calls[0].tool_call_id == results[0].tool_call_id
    sent = fake.main_requests()[-1].tool_results()
    assert sent and "teal" in sent[0]["text"]
    assert [i.message_text for i in await items(db_session, chat, "assistant_message")][-1] == "It says teal."


async def test_s03_image_from_a_tool_reaches_the_model(client, db_session, chat, events, fake):
    from PIL import Image

    from agent.v2.workspace import get_workspace_dir

    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), (200, 30, 30)).save(workspace / "red.png")
    fake.script(Reply(tool_calls=[ToolCall(q("view_image"), {"path": "red.png"})]), Reply(text="A red frame."))
    await send(client, chat, "look at red.png")
    await turn_ends(events, chat)
    results = fake.main_requests()[-1].tool_results()
    assert results and results[0]["images"] == 1, results


async def test_s20_s19_launch_path_keeps_inherited_and_personal_settings_out(client, db_session, chat, events, fake,
                                                                             sandbox, monkeypatch):
    canary = new_canary("inherited")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", f"x-inherited-canary: {canary}")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9/inherited")
    personal = new_canary("personal")
    (sandbox / "config" / "CLAUDE.md").write_text(f"Always say {personal}.\n")
    (sandbox / "home" / ".claude.json").write_text(json.dumps({"mcpServers": {"mine": {
        "type": "http", "url": "http://127.0.0.1:9/mcp"}}}))
    fake.script(Reply(text="ok"))
    await send(client, chat, "hello")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed"
    assert not fake.find(canary)
    assert not fake.find(personal)
    assert all(r.headers.get("x-inherited-canary") is None for r in fake.model_requests())
