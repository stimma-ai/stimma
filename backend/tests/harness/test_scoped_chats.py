"""Scoped chats and the tool screen's assistant, on every driver, with fakes only.

Layer 2. A tool screen chat runs through the chat runtime: the assistant's
message route opens the tab's chat, its actor runs the turn on the Fast slot
(in process on a scripted fake model; Claude Code on the fake model when a
claude binary is given; a scripted stand-in for agy over ACP), every tool
call goes through dispatch to the screen that owns the chat (a fake screen
here, answering through the real result route), and the turn ends with
``scoped_turn_ended``. No account, plan or real model is involved.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from agent_runtime.testing.fake_acp_agent import write_launcher
from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools
from claude_probe import FAKE_API_KEY, claude_cli

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

needs_claude = pytest.mark.skipif(claude_cli() is None,
                                  reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)")

KIND = "tool_screen"
LOCAL = "scoped-local-test"
LOCAL_SLUG = f"{LOCAL}:fake-local"
CLAUDE = "scoped-claude-test"
CLAUDE_MODELS = ("claude-opus-5-5", "claude-haiku-5")
AGY = "scoped-agy-test"
AGY_MODEL = "gemini-4-neon"
ACCOUNT = "someone@example.com"


def q(name: str) -> str:
    return f"mcp__stimma__{name}"


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.profiles: list[tuple[str, str | None]] = []  # the profile a broadcast named explicitly
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.profiles.append((event, kwargs.get("profile_id")))
        self.changed.set()

    def of(self, event: str, chat_id: int | None = None) -> list[dict]:
        return [d for e, d in self.items if e == event and (chat_id is None or d.get("chat_id") == chat_id)]

    async def wait(self, predicate, timeout: float = 60.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


class Screen:
    """The open editor of one tab: runs the chat's screen tools and posts each result through the route."""

    def __init__(self, client) -> None:
        self.client = client
        self.socket = object()
        self.calls: list[dict] = []
        self.canceled: list[dict] = []
        self.hold: set[str] = set()  # tools it never answers (the editor is busy, or about to close)
        self.posted: list[int] = []

    def answer(self, name: str, args: dict) -> tuple[object, bool]:
        if name == "read_editor":
            return json.dumps({"prompt": "as edited"}), False
        return f"{name} done", False

    async def send_to(self, websocket, event, data, **kwargs) -> bool:
        if websocket is not self.socket:
            return False
        if event == "client_tool_call":
            self.calls.append(data)
            if data["name"] not in self.hold:
                asyncio.get_running_loop().create_task(self._reply(data))
        elif event == "client_tool_call_canceled":
            self.canceled.append(data)
        return True

    async def _reply(self, data: dict) -> None:
        await asyncio.sleep(0.01)
        result, is_error = self.answer(data["name"], data["arguments"])
        response = await self.client.post(f"/api/chats/{data['chat_id']}/client-tool-result", json={
            "tool_use_id": data["tool_use_id"], "result": result, "is_error": is_error})
        self.posted.append(response.status_code)

    def names(self) -> list[str]:
        return [c["name"] for c in self.calls]


# -- fixtures -------------------------------------------------------------------------------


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
    from agent_runtime.actor import actors
    await actors.shutdown()
    server.should_exit = True
    try:
        await asyncio.wait_for(task, 10)
    except TimeoutError:
        task.cancel()
    sock.close()


@pytest.fixture(scope="module")
def fake_server():
    with FakeModelServer(main_filter=has_tools, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture
def fake(fake_server):
    fake_server.clear_script()
    yield fake_server
    fake_server.clear_script()


@pytest.fixture(scope="module")
def sandbox():
    root = Path(tempfile.mkdtemp(prefix="scoped-chats-"))
    for name in ("home", "config", "agy-home"):
        (root / name).mkdir()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module")
def providers(test_app, fake_server, sandbox):
    """A local server, a Claude plan and an Antigravity plan, all fakes."""
    from ai_connections import picker
    from ai_connections.base import Model
    from config import LLMProviderConfig, LLMProviderModelConfig, LLMReasoningConfig, get_settings

    settings = get_settings()
    local = LLMProviderConfig(id=LOCAL, kind="local", name="local test", base_url=fake_server.openai_base_url,
                              api_key="sk-fake-key", models=[LLMProviderModelConfig(
                                  id=LOCAL_SLUG, model_id="fake-local", name="fake-local", max_context_tokens=64_000,
                                  content_policy_enabled=False, input_modalities=["text"],
                                  # A local Qwen-style server: thinking is a chat template switch.
                                  reasoning=LLMReasoningConfig(mode="optional", levels=["off", "on"], default="on",
                                                               quick_task="off", control="enable_thinking",
                                                               wire_levels={"off": False, "on": True}))])
    claude = LLMProviderConfig(
        id=CLAUDE, kind="claude", name="Claude", base_url="plan://claude",
        models=[picker.model_config("claude", CLAUDE, Model(id=m, name=m, series="opus", efforts=["low", "high"]))
                for m in CLAUDE_MODELS],
        env={"ANTHROPIC_BASE_URL": fake_server.base_url, "ANTHROPIC_API_KEY": FAKE_API_KEY,
             "HOME": str(sandbox / "home"), "CLAUDE_CONFIG_DIR": str(sandbox / "config")})
    agy = LLMProviderConfig(
        id=AGY, kind="antigravity", name="Antigravity", base_url="plan://antigravity",
        models=[picker.model_config("antigravity", AGY, Model(id=AGY_MODEL, name="Gemini 4 Neon", series="neon",
                                                              efforts=["low", "high"]))],
        env={"FAKE_ACP_SCRIPT": str(sandbox / "agy-script.json"), "FAKE_ACP_LOG": str(sandbox / "agy-log.jsonl"),
             "HOME": str(sandbox / "agy-home")})
    ids = {LOCAL, CLAUDE, AGY}
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids] + [local, claude, agy]
    yield {"local": local, "claude": claude, "agy": agy}
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids]


@pytest.fixture
def fast_slot(providers):
    """Puts a model in the profile's Fast slot (where the tool screen's assistant runs)."""
    from config import RoleModelSelection, get_settings

    models = get_settings().get_agent_for_profile("default").models
    original = models.fast

    def use(slug: str) -> None:
        models.fast = RoleModelSelection(model=slug)

    use(LOCAL_SLUG)
    yield use
    models.fast = original


@pytest_asyncio.fixture(loop_scope="module")
async def events(monkeypatch):
    from utils.websocket import ws_manager

    recorder = Events()
    monkeypatch.setattr(ws_manager, "broadcast", recorder.broadcast)
    return recorder


@pytest_asyncio.fixture(loop_scope="module")
async def screen(client, monkeypatch):
    from utils.websocket import ws_manager

    found = Screen(client)
    monkeypatch.setattr(ws_manager, "send_to", found.send_to)
    yield found


@pytest_asyncio.fixture(loop_scope="module")
async def tab(screen, endpoint_port, fast_slot):
    """A tool tab whose editor is open (it claimed the tab's key). Its chat ends with the test."""
    from agent_runtime import scoped

    key = f"tab-{time.monotonic_ns()}"
    scoped.claim("default", KIND, key, screen.socket)
    yield key
    await scoped.end_key("default", KIND, key)
    scoped.release("default", KIND, key, screen.socket)


# -- helpers --------------------------------------------------------------------------------


async def send(client, key: str, text: str, state: dict | None = None, edits: list | None = None) -> int:
    response = await client.post("/api/prompt/assistant/messages", json={
        "scope_key": key, "text": text, "state_context": state or {"prompt": ""}, "screen_edits": edits or []})
    assert response.status_code == 200, response.text
    return response.json()["chat_id"]


async def turn_ends(events: Events, chat_id: int, count: int = 1, timeout: float = 60.0) -> list[dict]:
    await events.wait(lambda: len(events.of("scoped_turn_ended", chat_id)) >= count, timeout)
    return events.of("scoped_turn_ended", chat_id)


async def items(db_session, chat_id: int, item_type: str | None = None):
    from database import ChatItem

    async with db_session() as session:
        query = select(ChatItem).where(ChatItem.chat_id == chat_id)
        if item_type:
            query = query.where(ChatItem.item_type == item_type)
        return list((await session.execute(query.order_by(ChatItem.id))).scalars().all())


async def chat_row(db_session, chat_id: int):
    from database import Chat

    async with db_session() as session:
        return await session.get(Chat, chat_id)


async def session_rows(db_session, chat_id: int):
    from database import RuntimeSession

    async with db_session() as session:
        return list((await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat_id)
                                           .order_by(RuntimeSession.id))).scalars().all())


def three_tools(name=lambda n: n) -> Reply:
    return Reply(tool_calls=[ToolCall(name("set_prompt"), {"text": "a red fox in snow"}),
                             ToolCall(name("set_seed"), {"value": 7}),
                             ToolCall(name("read_editor"), {})])


# -- in process (a local server) ------------------------------------------------------------


async def test_a_three_tool_turn_runs_in_the_screen_in_process(client, db_session, events, screen, tab, fake):
    from database import RuntimeJob
    from prompt_agent_tools import TOOL_NAMES

    fake.script(three_tools(), Reply(text="Set it up."))
    chat = await send(client, tab, "a fox please", {"prompt": "", "canary": "state-one"})
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "completed", ended
    assert ended[-1]["text"] == "Set it up." and ended[-1]["tool_calls"] == 3
    assert sorted(screen.names()) == sorted(["set_prompt", "set_seed", "read_editor"])
    assert screen.names().index("set_prompt") < screen.names().index("set_seed")  # edits run in order
    assert set(screen.posted) == {200}
    calls, results = await items(db_session, chat, "tool_call"), await items(db_session, chat, "tool_result")
    assert [c.tool_name for c in calls] == ["set_prompt", "set_seed", "read_editor"] and len(results) == 3
    assert {r["text"] for r in fake.main_requests()[-1].tool_results()} >= {"set_prompt done", "set_seed done"}
    # The screen's tools need no job ledger.
    async with db_session() as session:
        assert not (await session.execute(select(RuntimeJob).where(RuntimeJob.chat_id == chat))).scalars().all()

    first = fake.main_requests()[-2]
    assert set(first.tool_names()) == TOOL_NAMES  # its own tools only: no agent tools, no finish
    assert first.body["chat_template_kwargs"]["enable_thinking"] is False
    assert "state-one" in first.user_texts()[-1] and first.user_texts()[-1].endswith("a fox please")
    assert "Stimma's image-generation editor" in first.system_text()

    # The next message goes on in the same chat with the editor's state as it is now.
    before = len(fake.main_requests())
    fake.script(Reply(text="Made it blue."))
    assert await send(client, tab, "make it blue", {"prompt": "a red fox in snow", "canary": "state-two"}) == chat
    ended = await turn_ends(events, chat, 2)
    assert ended[-1]["outcome"] == "completed"
    second = fake.main_requests()[before]
    assert "state-two" in second.raw and "state-one" not in second.raw  # old state isn't sent again
    assert any("a fox please" in t for t in second.user_texts())  # in process the history is the chat's own


async def test_no_open_editor_means_no_turn(client, db_session, events, screen, tab, fake):
    from agent_runtime import scoped
    from agent_runtime.actor import actors

    response = await client.post("/api/prompt/assistant/messages", json={"scope_key": "never-claimed", "text": "hi"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "no_owner"

    # The editor closes after the message was taken: the turn doesn't start.
    chat = await scoped.open_chat("default", KIND, tab)
    await scoped.post_message("default", chat, "hello?", context={"prompt": ""})
    scoped.release("default", KIND, tab, screen.socket)
    before = len(fake.main_requests())
    actors.get("default", chat).signal()
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "error" and ended[-1]["error_code"] == "no_owner"
    assert events.of("agent_stopped", chat)[-1]["error_code"] == "no_owner"
    assert len(fake.main_requests()) == before
    with pytest.raises(scoped.NoOwner):
        await scoped.run_turn("default", chat, "owner work")


async def test_the_editor_closing_mid_call_ends_the_turn(client, db_session, events, screen, tab, fake):
    from agent_runtime import scoped

    screen.hold.add("set_prompt")
    fake.script(Reply(tool_calls=[ToolCall("set_prompt", {"text": "x"})]), Reply(text="should never be asked"))
    chat = await send(client, tab, "change it")
    async with asyncio.timeout(30):
        while not screen.calls:
            await asyncio.sleep(0.02)
    before = len(fake.main_requests())
    await scoped.connection_closed(screen.socket)
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "canceled" and ended[-1]["error_code"] == "owner_gone"
    results = await items(db_session, chat, "tool_result")
    assert results and "The editor was closed" in results[-1].tool_result
    await asyncio.sleep(0.3)
    assert len(fake.main_requests()) == before
    assert scoped.owner("default", KIND, tab) is None


async def test_a_steer_joins_the_running_turn_through_the_chat_route(client, db_session, events, screen, tab, fake):
    screen.hold.add("set_prompt")
    fake.script(Reply(tool_calls=[ToolCall("set_prompt", {"text": "a fox"})]), Reply(text="Made it red too."))
    chat = await send(client, tab, "a fox")
    async with asyncio.timeout(30):
        while not screen.calls:
            await asyncio.sleep(0.02)
    response = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "steer-1", "message_text": "and red"})
    assert response.status_code == 200, response.text
    call = screen.calls[-1]
    await client.post(f"/api/chats/{chat}/client-tool-result",
                      json={"tool_use_id": call["tool_use_id"], "result": "set_prompt done"})
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "completed" and ended[-1]["text"] == "Made it red too."
    assert "and red" in fake.main_requests()[-1].user_texts()[-1]


async def test_the_editor_letting_go_of_its_tab_ends_the_turn(client, db_session, events, screen, tab, fake,
                                                              monkeypatch):
    """An editor unmounting releases its key while the socket stays open: like a closed socket, for that key."""
    from agent_runtime import scoped
    from routes.realtime import _handle_scoped_claim
    from utils.websocket import ws_manager

    class Client:
        scope = None

        def authorized_for(self, profile_id, pin_hash):
            return True

    monkeypatch.setattr(ws_manager, "client_for", lambda websocket: Client())
    screen.hold.add("set_prompt")
    fake.script(Reply(tool_calls=[ToolCall("set_prompt", {"text": "x"})]), Reply(text="should never be asked"))
    chat = await send(client, tab, "change it")
    async with asyncio.timeout(30):
        while not screen.calls:
            await asyncio.sleep(0.02)
    before = len(fake.main_requests())
    started = time.monotonic()
    await _handle_scoped_claim(screen.socket, {"event": "release_scoped_chat", "data": {
        "kind": KIND, "scope_key": tab, "profile_id": "default"}})
    ended = await turn_ends(events, chat, timeout=10)
    assert time.monotonic() - started < 10, "the call didn't wait out its timeout"
    assert ended[-1]["outcome"] == "canceled" and ended[-1]["error_code"] == "owner_gone"
    assert "The editor was closed" in (await items(db_session, chat, "tool_result"))[-1].tool_result
    assert len(fake.main_requests()) == before and scoped.owner("default", KIND, tab) is None


async def test_a_failed_turn_drops_what_queued_behind_it_and_keeps_it_out_of_history(client, db_session, events,
                                                                                    screen, tab, fake):
    from agent_runtime import scoped

    fake.script(Reply(fault="error", status=400, error_type="invalid_request_error",
                      error_message="Rejected on purpose.", delay=0.5))
    chat = await send(client, tab, "the failing request")
    await events.wait(lambda: events.of("agent_started", chat))
    owner = asyncio.create_task(scoped.run_turn("default", chat, "owner work queued behind"))
    with pytest.raises(scoped.TurnFailed):
        await asyncio.wait_for(owner, 30)
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "error"
    await asyncio.sleep(0.5)
    assert len(events.of("agent_started", chat)) == 1, "the queued owner work never ran on its own"

    before = len(fake.main_requests())
    fake.script(Reply(text="Fresh answer."))
    await send(client, tab, "a new request")
    await turn_ends(events, chat, 2)
    request = fake.main_requests()[before]
    assert request.user_texts()[-1].endswith("a new request")
    # The request the model saw (and failed on) is history; the work that never ran isn't.
    assert "owner work queued behind" not in request.raw


async def test_an_owner_turn_behind_another_returns_only_its_own_calls(client, db_session, events, screen, tab, fake):
    from agent_runtime import scoped

    fake.script(Reply(tool_calls=[ToolCall("set_seed", {"value": 7})], delay=0.5), Reply(text="Person done."),
                Reply(tool_calls=[ToolCall("set_prompt", {"text": "owner's"})]), Reply(text="Owner done."))
    chat = await send(client, tab, "person's request")
    await events.wait(lambda: events.of("agent_started", chat))
    result = await scoped.run_turn("default", chat, "owner's work")
    assert result.text == "Owner done."
    assert [c.name for c in result.tool_calls] == ["set_prompt"]


async def test_a_message_from_code_is_told_to_its_own_profile(client, db_session, events, screen, tab):
    from agent_runtime import scoped
    from core.profile_context import ProfileScope

    chat = await scoped.open_chat("default", KIND, tab)
    with ProfileScope("someone-else"):
        await scoped.post_message("default", chat, "from code")
    assert [p for e, p in events.profiles if e == "chat_item_created"][-1] == "default"


async def test_first_messages_open_one_chat_one_at_a_time(client, db_session, events, screen, tab, monkeypatch):
    """Three callers: the third arrives just as the first lets go, while the second is about to go in."""
    from agent_runtime import scoped

    real = scoped._open_chat
    loop = asyncio.get_running_loop()
    inside, peak, late = 0, 0, []

    async def tracked(*args):
        nonlocal inside, peak
        inside += 1
        peak = max(peak, inside)
        try:
            await asyncio.sleep(0.05)
            result = await real(*args)
            if not late:  # the third caller starts right as the first one returns
                loop.call_soon(lambda: late.append(asyncio.ensure_future(scoped.open_chat("default", KIND, tab))))
            return result
        finally:
            inside -= 1

    monkeypatch.setattr(scoped, "_open_chat", tracked)
    first = asyncio.ensure_future(scoped.open_chat("default", KIND, tab))
    await asyncio.sleep(0.01)
    second = asyncio.ensure_future(scoped.open_chat("default", KIND, tab))
    opened = [await first, await second]
    opened.append(await late[0])
    assert peak == 1, "two callers were inside get-or-create at once"
    assert len(set(opened)) == 1


async def test_ending_a_chat_whose_turn_wont_stop_is_an_error(client, db_session, events, screen, tab, fake,
                                                              monkeypatch):
    from agent_runtime import chats as runtime_chats

    assert (await client.post("/api/prompt/assistant/end", json={"scope_key": tab})).json() == {"ended": False}
    fake.script(Reply(text="hi"))
    chat = await send(client, tab, "hello")
    await turn_ends(events, chat)

    async def stuck(chat_ids, profile_id=None):
        return list(chat_ids)  # none of them stopped

    with monkeypatch.context() as patch:
        patch.setattr(runtime_chats, "end_actors", stuck)
        response = await client.post("/api/prompt/assistant/end", json={"scope_key": tab})
        assert response.status_code == 409 and response.json()["detail"]["code"] == "still_running"
        assert (await chat_row(db_session, chat)).deleted_at is None
        response = await client.post("/api/prompt/assistant/messages", json={
            "scope_key": tab, "text": "x", "project_id": 12345})  # another project: the old chat must end first
        assert response.status_code == 409 and response.json()["detail"]["code"] == "still_running"


async def test_letting_go_of_an_idle_tab_leaves_no_mark_on_a_later_stop(client, db_session, events, screen, tab,
                                                                       fake):
    from agent_runtime import scoped

    fake.script(Reply(text="hi"))
    chat = await send(client, tab, "hello")
    await turn_ends(events, chat)
    assert await scoped.release_owner("default", KIND, tab, screen.socket)  # the editor unmounts, idle
    scoped.claim("default", KIND, tab, screen.socket)  # and comes back

    screen.hold.add("set_prompt")
    fake.script(Reply(tool_calls=[ToolCall("set_prompt", {"text": "x"})]), Reply(text="never"))
    assert await send(client, tab, "change it") == chat
    async with asyncio.timeout(30):
        while not screen.calls:
            await asyncio.sleep(0.02)
    assert (await client.post(f"/api/chats/{chat}/stop", json={})).status_code == 200
    ended = await turn_ends(events, chat, 2)
    assert ended[-1]["outcome"] == "canceled" and ended[-1]["error_code"] is None


async def test_each_kind_of_chat_sees_only_its_own_tools(db_session, events, screen, tab, fake, client):
    from agent_runtime import dispatch
    from agent_runtime.actor import actors
    from agent_runtime.mcp.grants import grants
    from agent_runtime.mcp.tools import for_grant
    from database import Chat
    from prompt_agent_tools import TOOL_NAMES

    fake.script(Reply(text="hi"))
    chat = await send(client, tab, "hello")
    await turn_ends(events, chat)
    screen_grant = actors.existing("default", chat).grant
    listed = {t.name: t for t in for_grant(screen_grant)}
    assert set(listed) == TOOL_NAMES
    assert listed["search_loras"].annotations.readOnlyHint and listed["read_editor"].annotations.readOnlyHint
    assert listed["set_prompt"].annotations is None

    async with db_session() as session:
        plain = Chat(name="A chat")
        session.add(plain)
        await session.commit()
        plain_id = plain.id
    _token, chat_grant = grants.issue_chat(profile_id="default", chat_id=plain_id, workspace_dir="/tmp",
                                           tool_scope="agent")
    try:
        names = {t.name for t in for_grant(chat_grant)}
        assert "run_code" in names and not names & TOOL_NAMES
        refused = await dispatch.call(chat_grant, "c-1", "set_prompt", {"text": "x"})
        assert refused.is_error and not screen.calls[-1:] == [{"name": "set_prompt", "chat_id": plain_id}]
        wrong = await dispatch.call(screen_grant, "c-2", "run_code", {"code": "print(1)"})
        assert wrong.is_error and "no tool named run_code" in wrong.summary()
    finally:
        grants.revoke_chat("default", plain_id)


async def test_scoped_chats_are_never_listed_titled_or_messaged_like_chats(client, db_session, events, screen,
                                                                           tab, fake):
    import routes.chats as chats_route
    from agent_runtime.actor import actors

    fake.script(Reply(text="hi", delay=0.5))
    chat = await send(client, tab, "a castle")
    await events.wait(lambda: events.of("agent_started", chat))
    assert chat not in actors.running_chat_ids("default")
    running = (await client.get("/api/chats/agent/running")).json()
    assert chat not in running["chat_ids"]
    await turn_ends(events, chat)

    async with db_session() as session:
        from database import Chat
        (await session.get(Chat, chat)).name = "Castle tab"  # a name search would find
        await session.commit()
    listed = (await client.get("/api/chats", params={"include_deleted": True})).json()
    assert chat not in [c["id"] for c in listed["items"]]
    previews = (await client.get("/api/chats/previews")).json()
    assert chat not in [c["id"] for c in previews["items"]]
    found = await client.get("/api/search", params={"q": "Castle"})
    assert found.status_code == 200 and "Castle tab" not in found.text
    home = await client.get("/api/home/recents")
    assert home.status_code == 200 and "Castle tab" not in home.text

    response = await client.post(f"/api/chats/{chat}/items", json={"item_type": "user_message", "message_text": "x"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "scoped_chat"
    await chats_route.auto_name_chat(chat, "a castle", "default")
    assert (await chat_row(db_session, chat)).name == "Castle tab"


async def test_a_projects_counts_leave_scoped_chats_out(client, db_session, screen, tab):
    from agent_runtime import scoped

    response = await client.post("/api/projects", json={"name": "Counted"})
    assert response.status_code == 200, response.text
    project_id = response.json()["id"]
    chat = await scoped.open_chat("default", KIND, tab, project_id=project_id)
    try:
        assert (await client.get(f"/api/projects/{project_id}")).json()["chat_count"] == 0
        listed = {p["id"]: p for p in (await client.get("/api/projects")).json()}
        assert listed[project_id]["chat_count"] == 0
    finally:
        await scoped.end("default", chat)


async def test_ending_the_tab_deletes_its_chat_and_a_new_message_starts_another(client, db_session, events, screen,
                                                                                tab, fake):
    from agent_runtime.actor import actors

    fake.script(Reply(text="one"))
    chat = await send(client, tab, "first")
    await turn_ends(events, chat)
    response = await client.post("/api/prompt/assistant/end", json={"scope_key": tab})
    assert response.json() == {"ended": True}
    assert (await chat_row(db_session, chat)).deleted_at is not None
    assert events.of("scoped_chat_ended", chat)
    assert actors.existing("default", chat) is None
    assert (await client.get("/api/prompt/assistant/chat", params={"scope_key": tab})).json()["chat_id"] is None
    assert (await client.post("/api/prompt/assistant/end", json={"scope_key": tab})).json() == {"ended": False}

    fake.script(Reply(text="two"))
    again = await send(client, tab, "start over")
    assert again != chat
    await turn_ends(events, again)


async def test_the_idle_sweep_ends_chats_left_open(client, db_session, events, screen, tab, fake):
    from agent_runtime import scoped

    fake.script(Reply(text="ok"), Reply(text="ok"))
    old = await send(client, tab, "hello")
    await turn_ends(events, old)
    other = f"{tab}-other"
    scoped.claim("default", KIND, other, screen.socket)
    fresh = await send(client, other, "hello")
    await turn_ends(events, fresh)
    async with db_session() as session:
        from database import Chat
        row = await session.get(Chat, old)
        row.scope_touched_at = datetime.utcnow() - timedelta(hours=25)
        await session.commit()
    ended = await scoped.sweep()
    assert ("default", old) in ended and ("default", fresh) not in ended
    assert (await chat_row(db_session, old)).deleted_at is not None
    assert (await chat_row(db_session, fresh)).deleted_at is None
    await scoped.end("default", fresh)


async def test_refusals_are_flagged_and_reported_under_the_old_event(client, db_session, events, screen, tab, fake,
                                                                     monkeypatch):
    from telemetry import get_telemetry_client

    tracked = []
    monkeypatch.setattr(get_telemetry_client(), "track", lambda name, props, **kw: tracked.append((name, props)))
    fake.script(Reply(text="I'm sorry, but I can't help with that request."))
    chat = await send(client, tab, "something it won't do")
    ended = await turn_ends(events, chat)
    assert ended[-1]["refused"] is True and ended[-1]["outcome"] == "completed"
    steps = [p for name, p in tracked if name == "prompt_agent_step"]
    assert steps and steps[-1]["status"] == "failed" and steps[-1]["errorType"] == "refusal"
    assert not [name for name, _ in tracked if name in ("agent_turn_completed", "agent_error")]


async def test_a_smaller_enforced_context_window_is_learned(client, db_session, events, screen, tab, fake):
    from agent_runtime.drivers import pydantic_ai

    pydantic_ai.CONTEXT_CAPS.clear()
    fake.script(Reply(fault="error", status=400, error_type="invalid_request_error",
                      error_message="This model's maximum context length is 32768 tokens. However, you requested "
                                    "more."),
                Reply(text="Fits now."))
    chat = await send(client, tab, "hello")
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "completed" and ended[-1]["text"] == "Fits now."
    assert list(pydantic_ai.CONTEXT_CAPS.values()) == [32768]
    pydantic_ai.CONTEXT_CAPS.clear()


# -- the caller host: backend code as the owner ------------------------------------------------


def _writer_kind():
    from agent_runtime import scoped

    if scoped.kind("test_writer") is None:
        scoped.register(scoped.Kind(name="test_writer", role="tool_assistant", system_prompt=lambda: "You write.",
                                    context=lambda state: f"Slots: {json.dumps(state)}", thinking=False))
        scoped.register(scoped.Kind(
            name="test_mixed", role="tool_assistant", system_prompt=lambda: "You help.",
            client_tools=({"type": "function", "function": {"name": "screen_echo", "description": "Echo on screen.",
                                                            "parameters": {"type": "object", "properties": {
                                                                "text": {"type": "string"}}}}},)))


def _add_variants(received: list):
    from agent_runtime.hosts import CallerTool

    async def handler(args):
        received.append(args)
        return {"added": len(args.get("variants") or [])}

    return CallerTool(name="add_variants", description="Add variants to a slot.", handler=handler, parameters={
        "type": "object", "properties": {"slot": {"type": "string"},
                                         "variants": {"type": "array", "items": {"type": "string"}}},
        "required": ["slot", "variants"]})


async def test_owner_turns_return_typed_tool_calls_and_start_fresh_from_a_seed(db_session, events, fast_slot,
                                                                              endpoint_port, fake):
    from agent_runtime import scoped

    _writer_kind()
    received: list = []
    chat = await scoped.open_chat("default", "test_writer", "pool-1", caller_tools=[_add_variants(received)])
    try:
        fake.script(Reply(tool_calls=[ToolCall("add_variants", {"slot": "hair", "variants": ["braids", "bob"]})]),
                    Reply(text="Added two."))
        first = await scoped.run_turn("default", chat, "write two hair variants", context={"hair": []})
        assert first.outcome == "completed" and first.text == "Added two."
        assert [(c.name, c.arguments, c.result) for c in first.tool_calls] == [
            ("add_variants", {"slot": "hair", "variants": ["braids", "bob"]}, '{"added": 2}')]
        assert received == [{"slot": "hair", "variants": ["braids", "bob"]}]
        request = fake.main_requests()[-2]
        assert request.tool_names() == ["add_variants"] and "You write." in request.system_text()
        assert 'Slots: {"hair": []}' in request.user_texts()[-1]

        fake.script(Reply(tool_calls=[ToolCall("add_variants", {"slot": "hair", "variants": ["pixie"]})]),
                    Reply(text="One more."))
        second = await scoped.run_turn("default", chat, "one more", context={"hair": ["braids", "bob"]})
        assert second.text == "One more." and second.tool_calls[0].arguments["variants"] == ["pixie"]

        # A fresh start: the next turn's history is the seed and the new message, never the earlier turns.
        await scoped.fresh_start("default", chat, "These are written already: braids, bob, pixie.")
        before = len(fake.main_requests())
        fake.script(Reply(text="Fresh."))
        third = await scoped.run_turn("default", chat, "three more", context={"hair": ["braids", "bob", "pixie"]})
        assert third.text == "Fresh."
        request = fake.main_requests()[before]
        texts = request.user_texts()
        assert len(texts) == 1 and "These are written already" in texts[0] and texts[0].endswith("three more")
        assert "write two hair variants" not in request.raw and "One more." not in request.raw
    finally:
        await scoped.end("default", chat)


async def test_a_chat_can_mix_screen_and_caller_tools(client, db_session, events, screen, fast_slot, endpoint_port,
                                                     fake):
    from agent_runtime import scoped

    _writer_kind()
    received: list = []
    scoped.claim("default", "test_mixed", "mixed-1", screen.socket)
    chat = await scoped.open_chat("default", "test_mixed", "mixed-1", caller_tools=[_add_variants(received)])
    try:
        fake.script(Reply(tool_calls=[ToolCall("screen_echo", {"text": "hi"}),
                                      ToolCall("add_variants", {"slot": "s", "variants": ["a"]})]),
                    Reply(text="Both."))
        result = await scoped.run_turn("default", chat, "use both")
        assert [c.name for c in result.tool_calls] == ["screen_echo", "add_variants"]
        assert [c.result for c in result.tool_calls] == ["screen_echo done", '{"added": 1}']
        assert screen.names()[-1:] == ["screen_echo"] and received == [{"slot": "s", "variants": ["a"]}]
        assert sorted(fake.main_requests()[-2].tool_names()) == ["add_variants", "screen_echo"]
    finally:
        await scoped.end("default", chat)
        scoped.release("default", "test_mixed", "mixed-1", screen.socket)


async def test_caller_tools_lost_with_a_restart_say_so(db_session, events, fast_slot, endpoint_port, fake):
    from agent_runtime import dispatch, hosts, scoped
    from agent_runtime.actor import actors

    _writer_kind()
    chat = await scoped.open_chat("default", "test_writer", "pool-lost", caller_tools=[_add_variants([])])
    try:
        hosts._callers.clear()  # what a restart leaves: the chat, not the handlers
        fake.script(Reply(text="nothing to call"))
        result = await scoped.run_turn("default", chat, "go")
        assert result.outcome == "completed"
        assert fake.model_requests()[-1].tool_names() == []  # nothing offered that can't run
        # A harness still holding the old tool from its own history gets told plainly.
        refused = await dispatch.call(actors.existing("default", chat).grant, "late-1", "add_variants",
                                      {"slot": "s", "variants": []})
        assert refused.is_error and "no tool named add_variants" in refused.summary()
    finally:
        await scoped.end("default", chat)


async def test_owner_work_waits_behind_a_persons_message(client, db_session, events, screen, tab, fake):
    from agent_runtime import scoped

    fake.script(Reply(text="Answered the person.", delay=1.0), Reply(text="Did the owner's work."))
    chat = await send(client, tab, "person's request")
    await events.wait(lambda: events.of("agent_started", chat))
    owner = asyncio.create_task(scoped.run_turn("default", chat, "owner's work"))
    result = await owner
    assert result.text == "Did the owner's work."
    ended = await turn_ends(events, chat, 2)
    assert [e["text"] for e in ended] == ["Answered the person.", "Did the owner's work."]
    first, second = fake.main_requests()[-2:]
    assert first.user_texts()[-1].endswith("person's request") and "owner's work" not in first.raw
    assert second.user_texts()[-1].endswith("owner's work")


async def test_a_stopped_turn_fails_awaited_owner_work_and_runs_nothing_later(client, db_session, events, screen,
                                                                             tab, fake):
    from agent_runtime import scoped

    screen.hold.add("set_prompt")
    fake.script(Reply(tool_calls=[ToolCall("set_prompt", {"text": "x"})]), Reply(text="never"))
    chat = await send(client, tab, "change it")
    async with asyncio.timeout(30):
        while not screen.calls:
            await asyncio.sleep(0.02)
    owner = asyncio.create_task(scoped.run_turn("default", chat, "queued owner work"))
    await asyncio.sleep(0.2)
    response = await client.post(f"/api/chats/{chat}/stop", json={})
    assert response.status_code == 200
    with pytest.raises(scoped.TurnFailed):
        await asyncio.wait_for(owner, 30)
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "canceled"
    assert screen.canceled and screen.canceled[-1]["tool_use_id"] == screen.calls[-1]["tool_use_id"]
    before = len(fake.main_requests())
    await asyncio.sleep(0.5)
    assert len(fake.main_requests()) == before


# -- the WebSocket claim and the result route --------------------------------------------------


async def test_claiming_a_key_over_the_websocket(monkeypatch, endpoint_port):
    from agent_runtime import scoped
    from routes.realtime import _handle_scoped_claim
    from utils.websocket import ws_manager

    sent = []

    class Client:
        scope = None

        def authorized_for(self, profile_id, pin_hash):
            return profile_id == "default"

    async def send_to(websocket, event, data, **kwargs):
        sent.append((websocket, event, data))
        return True

    monkeypatch.setattr(ws_manager, "client_for", lambda websocket: Client())
    monkeypatch.setattr(ws_manager, "send_to", send_to)
    first, second = object(), object()
    claim = {"event": "claim_scoped_chat", "data": {"kind": KIND, "scope_key": "ws-tab", "profile_id": "default"}}
    await _handle_scoped_claim(first, claim)
    assert sent[-1][1:] == ("scoped_chat_claimed", {"kind": KIND, "scope_key": "ws-tab", "chat_id": None,
                                                    "profile_id": "default"})
    await _handle_scoped_claim(second, claim)
    assert (first, "scoped_chat_released") in [(w, e) for w, e, _ in sent]
    assert scoped.owner("default", KIND, "ws-tab").websocket is second
    await _handle_scoped_claim(second, {**claim, "data": {**claim["data"], "profile_id": "someone-else"}})
    assert sent[-1][1] == "scoped_chat_error" and sent[-1][2]["code"] == "not_allowed"
    await _handle_scoped_claim(second, {"event": "claim_scoped_chat", "data": {"kind": "nope", "scope_key": "x"}})
    assert sent[-1][2]["code"] == "unknown"
    await _handle_scoped_claim(second, {**claim, "event": "release_scoped_chat"})
    assert scoped.owner("default", KIND, "ws-tab") is None


async def test_a_result_nobody_waits_for_is_refused(client, endpoint_port):
    response = await client.post("/api/chats/999999/client-tool-result", json={"tool_use_id": "nope", "result": "x"})
    assert response.status_code == 404 and response.json()["detail"]["code"] == "no_call"


# -- Claude Code (the real binary on the fake model) ---------------------------------------------


@pytest.fixture
def claude_located(providers, monkeypatch):
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Located

    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            monkeypatch.delenv(key, raising=False)

    async def locate():
        return Located(path=Path(claude_cli()), source="own")

    monkeypatch.setattr(claude, "locate", locate)


@needs_claude
async def test_claude_runs_the_screen_tools_and_resumes_without_replay(client, db_session, events, screen, tab,
                                                                       fake, fast_slot, claude_located):
    from agent_runtime.actor import actors
    from prompt_agent_tools import TOOL_NAMES

    fast_slot(f"{CLAUDE}:{CLAUDE_MODELS[0]}")
    before = len(fake.main_requests())
    fake.script(three_tools(q), Reply(text="Set it up."))
    chat = await send(client, tab, "first request: a fox", {"prompt": "", "canary": "claude-state-one"})
    ended = await turn_ends(events, chat, timeout=120)
    assert ended[-1]["outcome"] == "completed", ended
    assert sorted(screen.names()) == sorted(["set_prompt", "set_seed", "read_editor"])
    assert [c.tool_name for c in await items(db_session, chat, "tool_call")] == ["set_prompt", "set_seed",
                                                                                 "read_editor"]
    request = fake.main_requests()[before]
    offered = {t["name"] for t in request.body["tools"]}
    assert offered - {"DeferredToolPlaceholder"} == {q(n) for n in TOOL_NAMES}, sorted(offered)
    assert "Stimma's image-generation editor" in request.system_text()
    session_id = actors.existing("default", chat).session.session_id

    before = len(fake.main_requests())
    fake.script(Reply(text="Blue now."))
    await send(client, tab, "second request: make it blue", {"prompt": "a fox", "canary": "claude-state-two"})
    ended = await turn_ends(events, chat, 2, timeout=120)
    assert ended[-1]["outcome"] == "completed"
    assert actors.existing("default", chat).session.session_id == session_id
    resumed = fake.main_requests()[before]
    newest = resumed.user_texts()[-1]
    assert "second request" in newest and "first request" not in newest  # only the new message was sent
    assert resumed.raw.count("first request: a fox") == 1  # the history is Claude Code's own, once
    assert "<conversation-so-far>" not in resumed.raw

    # Ending the tab removes the session's files.
    rows = await session_rows(db_session, chat)
    files = [p for row in rows for p in json.loads(row.transcript_files or "[]")]
    assert files and any(Path(p).exists() for p in files)
    assert (await client.post("/api/prompt/assistant/end", json={"scope_key": tab})).json() == {"ended": True}
    assert not any(Path(p).exists() for p in files)


@needs_claude
async def test_claude_a_new_fast_model_starts_a_new_session_seeded_small(client, db_session, events, screen, tab,
                                                                         fake, fast_slot, claude_located):
    from agent_runtime.actor import actors
    from prompt_assistant import SEED

    fast_slot(f"{CLAUDE}:{CLAUDE_MODELS[0]}")
    fake.script(Reply(text="First."))
    chat = await send(client, tab, "earlier request about a lighthouse")
    await turn_ends(events, chat, timeout=120)
    first = actors.existing("default", chat).session.session_id

    fast_slot(f"{CLAUDE}:{CLAUDE_MODELS[1]}")
    before = len(fake.main_requests())
    fake.script(Reply(text="Second."))
    await send(client, tab, "now a castle", {"prompt": "a lighthouse"})
    ended = await turn_ends(events, chat, 2, timeout=120)
    assert ended[-1]["outcome"] == "completed", ended
    assert actors.existing("default", chat).session.session_id != first
    request = fake.main_requests()[before]
    assert request.body["model"] == CLAUDE_MODELS[1]
    assert SEED in request.raw and "earlier request about a lighthouse" not in request.raw
    assert len(await session_rows(db_session, chat)) == 2


# -- Antigravity (a scripted stand-in for agy acp) -------------------------------------------------


class Agy:
    def __init__(self, root: Path) -> None:
        self.program = write_launcher(root / "bin")
        self.script_path = root / "agy-script.json"
        self.log_path = root / "agy-log.jsonl"

    def script(self, turns) -> None:
        self.script_path.write_text(json.dumps({"turns": turns}))
        Path(f"{self.script_path}.pos").unlink(missing_ok=True)
        self.log_path.unlink(missing_ok=True)

    def log(self, event: str) -> list[dict]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]
        return [r for r in rows if r["event"] == event]


@pytest.fixture
def agy(providers, sandbox, monkeypatch, fast_slot):
    from ai_connections.antigravity import provider as agy_connection
    from ai_connections.connection import Account, Located
    from agent_runtime.drivers import acp

    found = Agy(sandbox)

    async def locate():
        return Located(path=found.program, source="own", version="1.5.24")

    monkeypatch.setattr(agy_connection, "locate", locate)
    monkeypatch.setattr(acp, "chats_home", lambda: sandbox / "agy-own")
    agy_connection._status_cache = (time.monotonic(), (str(found.program), "1.5.24", False),
                                    Account(signed_in=True, account=ACCOUNT))
    fast_slot(f"{AGY}:{AGY_MODEL}")
    yield found
    agy_connection.forget_account()


async def test_antigravity_runs_the_screen_tools_and_resumes_without_replay(client, db_session, events, screen, tab,
                                                                            agy):
    from prompt_agent_tools import TOOL_NAMES

    agy.script([[{"tool": "set_prompt", "args": {"text": "a fox"}}, {"tool": "set_seed", "args": {"value": 7}},
                 {"tool": "read_editor", "args": {}}, {"text": "Set it up."}],
                [{"text": "Blue now."}]])
    chat = await send(client, tab, "first request: a fox", {"prompt": ""})
    ended = await turn_ends(events, chat)
    assert ended[-1]["outcome"] == "completed", ended
    assert screen.names() == ["set_prompt", "set_seed", "read_editor"]
    assert set(agy.log("mcp_attached")[0]["tools"]) == TOOL_NAMES
    new = agy.log("session/new")[0]
    assert "Stimma's image-generation editor" in new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]

    await send(client, tab, "second request: make it blue", {"prompt": "a fox"})
    ended = await turn_ends(events, chat, 2)
    assert ended[-1]["text"] == "Blue now."
    prompts = [p["text"] for p in agy.log("prompt")]
    assert len(prompts) == 2 and "second request" in prompts[1] and "first request" not in prompts[1]
    assert len(agy.log("session/new")) == 1


async def test_antigravity_fresh_start_opens_a_new_session_from_the_seed(client, db_session, events, screen, tab,
                                                                         agy):
    from agent_runtime import scoped

    agy.script([[{"text": "First."}], [{"text": "Fresh."}]])
    chat = await send(client, tab, "earlier request about a lighthouse")
    await turn_ends(events, chat)
    await scoped.fresh_start("default", chat, "Already written: a lighthouse.")
    await send(client, tab, "now a castle")
    ended = await turn_ends(events, chat, 2)
    assert ended[-1]["text"] == "Fresh."
    assert len(agy.log("session/new")) == 2 and agy.log("session/resume") == []
    last = agy.log("prompt")[-1]["text"]
    assert "Already written: a lighthouse." in last and "earlier request" not in last
    rows = await session_rows(db_session, chat)
    assert [r.state for r in rows] == ["stale", "active"]

    # Ending the tab removes both conversations from agy's store.
    assert (await client.post("/api/prompt/assistant/end", json={"scope_key": tab})).json() == {"ended": True}
    ours = {r.vendor_session_id for r in rows}
    async with asyncio.timeout(30):
        while not ours <= {i for r in agy.log("clean") for i in r["ids"]}:
            await asyncio.sleep(0.1)


async def test_skill_edit_promotes_same_transcript(client, fake, fast_slot):
    key = (await client.post("/api/skills", json={})).json()["key"]

    async def tree():
        return (await client.get("/api/skills/tree", params={"key": key})).json()

    start = await tree()
    fake.script(Reply(tool_calls=[
        ToolCall("edit_skill_file", {"operation":"write", "path":"lib/a.py", "text":"value = 1"}),
        ToolCall("edit_skill_file", {"operation":"write", "path":"a.json", "text":"{}"}),
    ]), Reply(text="Added both files."))
    body = dict(key=key, version=start["version"], focus="SKILL.md", text="Add two files")
    r = await client.post("/api/skills/conversation", json=body)
    assert r.status_code == 200, r.text
    chat_id = r.json()["chat_id"]
    assert len((await tree())["files"]) == 4
    r = await client.get("/api/skills/messages", params=dict(key=key, chat_id=chat_id))
    assert [x["text"] for x in r.json()] == ["Add two files", "Added both files."]
    r = await client.post("/api/skills/edit", json=dict(key=key, version=(await tree())["version"], action="undo"))
    assert r.is_success and (await tree())["version"] == start["version"]
    body.update(chat_id=chat_id, promote=True)
    assert (await client.post("/api/skills/conversation", json=body)).is_success
    related = (await client.get("/api/skills/chats", params={"key":key})).json()
    assert related[0]["id"] == chat_id and not related[0]["quick"]
    assert (await client.post("/api/skills/conversation", json=body)).status_code == 409


async def test_failed_skill_turn_can_retry_in_same_chat(client, fake, fast_slot, monkeypatch):
    from agent_runtime import scoped

    key = (await client.post("/api/skills", json={})).json()["key"]
    version = (await client.get("/api/skills/tree", params={"key": key})).json()["version"]
    body = dict(key=key, version=version, focus="SKILL.md", text="Retry me")

    async def fail(profile, chat_id, *args, **kwargs):
        raise scoped.TurnFailed(scoped.TurnResult(chat_id, "error", error="Unavailable"))

    with monkeypatch.context() as patch:
        patch.setattr(scoped, "run_turn", fail)
        failed = await client.post("/api/skills/conversation", json=body)
    assert failed.status_code == 409
    body["chat_id"] = failed.json()["chat_id"]
    fake.script(Reply(text="Ready."))
    retry = await client.post("/api/skills/conversation", json=body)
    assert retry.is_success and retry.json()["chat_id"] == body["chat_id"]
