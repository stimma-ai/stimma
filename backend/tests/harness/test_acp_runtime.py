"""The chat runtime on Antigravity: a scripted stand-in for agy acp, real chat routes and MCP endpoint.

Layer 2. A chat whose Agent model is an Antigravity plan model runs through
the runtime: the message route queues the input, the chat's actor starts the
ACP driver, the stand-in agent attaches to Stimma's stateful MCP endpoint with
the session's token and plays scripted turns (replies, Stimma tool calls,
built-in tool requests, quota stops), and the turn lands as ordinary chat
items. No Antigravity account or plan is involved.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from agent_runtime.testing.fake_acp_agent import write_launcher

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

PROVIDER_ID = "antigravity-plan-test"
MODEL_ID = "gemini-4-neon"
SLUG = f"{PROVIDER_ID}:{MODEL_ID}"
ACCOUNT = "someone@example.com"


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int) -> list[dict]:
        return [d for e, d in self.items if e == event and d.get("chat_id") == chat_id]

    async def wait(self, predicate, timeout: float = 30.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


class Fake:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.program = write_launcher(root / "bin")
        self.script_path = root / "script.json"
        self.log_path = root / "log.jsonl"
        self.home = root / "home"  # the user's own home (and agy folder)
        self.home.mkdir(exist_ok=True)
        self.own = root / "stimma-folder"  # the HOME of Stimma's own agy folder

    def script(self, turns=None, **conf) -> None:
        self.script_path.write_text(json.dumps({"turns": turns or [], **conf}))
        Path(f"{self.script_path}.pos").unlink(missing_ok=True)
        self.log_path.unlink(missing_ok=True)

    def log(self, event: str | None = None) -> list[dict]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]
        return [r for r in rows if event is None or r["event"] == event]

    async def wait(self, event: str, count: int = 1, timeout: float = 20.0) -> list[dict]:
        async with asyncio.timeout(timeout):
            while len(self.log(event)) < count:
                await asyncio.sleep(0.05)
        return self.log(event)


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


@pytest.fixture(autouse=True)
def no_chat_titles(monkeypatch):
    """A chat's title is a small call of its own on the same plan (its own agy session, covered in
    test_plan_small_calls); here it would take this chat's scripted turns."""
    import routes.chats as chats_route

    async def skip(*args, **kwargs):
        return None

    monkeypatch.setattr(chats_route, "auto_name_chat", skip)


@pytest.fixture(scope="module")
def sandbox():
    root = Path(tempfile.mkdtemp(prefix="acp-runtime-"))
    yield Fake(root)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def fake(sandbox):
    sandbox.script()
    yield sandbox


@pytest.fixture(autouse=True)
def stimma_folder(sandbox, monkeypatch):
    """Stimma's own agy folder for these chats, inside the test's sandbox."""
    from agent_runtime.drivers import acp

    monkeypatch.setattr(acp, "chats_home", lambda: sandbox.own)
    return sandbox.own / ".gemini"


@pytest.fixture(scope="module")
def agy_plan(test_app, sandbox):
    """An Antigravity plan connection whose program is the stand-in agent."""
    from ai_connections import picker
    from ai_connections.antigravity import provider as agy
    from ai_connections.base import Model
    from ai_connections.connection import Located
    from config import LLMProviderConfig, get_settings

    settings = get_settings()
    model = picker.model_config("antigravity", PROVIDER_ID, Model(id=MODEL_ID, name="Gemini 4 Neon", series="neon",
                                                                  efforts=["low", "medium", "high"]))
    entry = LLMProviderConfig(id=PROVIDER_ID, kind="antigravity", name="Antigravity", base_url="plan://antigravity",
                              models=[model], env={"FAKE_ACP_SCRIPT": str(sandbox.script_path),
                                                   "FAKE_ACP_LOG": str(sandbox.log_path), "HOME": str(sandbox.home)})
    settings.llm_providers = [p for p in settings.llm_providers if p.id != PROVIDER_ID] + [entry]
    original = agy.locate

    async def locate():
        return Located(path=sandbox.program, source="own", version="1.5.24")

    agy.locate = locate
    yield entry
    agy.locate = original
    agy.forget_account()
    settings.llm_providers = [p for p in settings.llm_providers if p.id != PROVIDER_ID]


def signed_in_as(sandbox, account: str | None) -> None:
    """What the connection last read of agy's sign-in (the runtime only ever reads this cache)."""
    from ai_connections.antigravity import provider as agy
    from ai_connections.connection import Account

    agy._status_cache = (time.monotonic(), (str(sandbox.program), "1.5.24", False),
                         Account(signed_in=True, account=account))


@pytest.fixture(autouse=True)
def signed_in(agy_plan, sandbox):
    signed_in_as(sandbox, ACCOUNT)
    yield


@pytest_asyncio.fixture(loop_scope="module")
async def events(monkeypatch):
    from utils.websocket import ws_manager

    recorder = Events()
    monkeypatch.setattr(ws_manager, "broadcast", recorder.broadcast)
    return recorder


@pytest_asyncio.fixture(loop_scope="module")
async def chat(db_session, agy_plan, endpoint_port):
    from agent_runtime.actor import actors
    from database import Chat

    async with db_session() as session:
        row = Chat(name="Antigravity check", model_slug=SLUG)
        session.add(row)
        await session.commit()
        chat_id = row.id
    yield chat_id
    await actors.forget("default", chat_id)


async def send(client, chat_id: int, text: str) -> None:
    response = await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": text})
    assert response.status_code == 200, response.text


async def items(db_session, chat_id: int, item_type: str | None = None):
    from database import ChatItem

    async with db_session() as session:
        query = select(ChatItem).where(ChatItem.chat_id == chat_id)
        if item_type:
            query = query.where(ChatItem.item_type == item_type)
        return list((await session.execute(query.order_by(ChatItem.id))).scalars().all())


async def turn_ends(events: Events, chat_id: int, count: int = 1, timeout: float = 30.0) -> list[dict]:
    await events.wait(lambda: len(events.of("agent_stopped", chat_id)) >= count, timeout)
    return events.of("agent_stopped", chat_id)


def error_items(rows) -> list[dict]:
    return [json.loads(r.item_metadata or "{}") for r in rows if r.item_type == "error"]


# ---------------------------------------------------------------------------


async def test_route_is_the_acp_driver(db_session, chat):
    from agent_runtime.routing import chat_route
    from database import Chat

    async with db_session() as session:
        route = await chat_route(session, await session.get(Chat, chat))
    assert (route.kind, route.model_id) == ("antigravity", MODEL_ID)


async def test_manual_skill_reaches_first_prompt(client, chat, events, fake):
    key = (await client.post("/api/skills", json={})).json()["key"]
    activated = await client.post(f"/api/chats/{chat}/invoke-skill", json={"name": key})
    assert activated.is_success, activated.text
    fake.script([[{"text": "Ready."}]])
    await send(client, chat, "test this")
    await turn_ends(events, chat)
    assert "## Instructions" in fake.log("prompt")[0]["text"]


async def test_s01_plain_reply_with_our_prompt_server_and_context(client, db_session, chat, events, fake):
    fake.script([[{"thought": "Short answer."}, {"text": "Hello from Antigravity."}]])
    await send(client, chat, "hi there")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed", error_items(await items(db_session, chat))
    replies = [i for i in await items(db_session, chat, "assistant_message")]
    assert [r.message_text for r in replies if r.message_text] == ["Hello from Antigravity."]
    thinking = [json.loads(r.item_metadata) for r in replies if not r.message_text]
    assert thinking and thinking[0]["thinking_status"] == "completed"
    assert events.of("llm_usage", chat)

    new = fake.log("session/new")[0]
    prompt = new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert len(prompt) > 500  # Stimma's own instructions
    assert [(s["name"], s["type"]) for s in new["servers"]] == [("stimma", "http")]
    assert new["servers"][0]["url"].endswith("/agent-mcp/")
    attached = fake.log("mcp_attached")[0]["tools"]
    assert {"run_code", "read_file", "ask_user"} <= set(attached) and "finish" not in attached
    sent = fake.log("prompt")[0]["text"]
    assert "<stimma-context" in sent and sent.rstrip().endswith("hi there")
    # The Agent slot's model and thinking level are the session's already: nothing to change.
    assert fake.log("set_config_option") == []


async def test_built_in_tools_are_left_out_of_a_chat_session_when_agy_honors_it(client, db_session, chat, events,
                                                                                 fake):
    fake.script([[{"tool": "glob", "args": {"pattern": "*"}}, {"builtin": "run_command", "command": "ls /"},
                  {"text": "Listed."}]], honor_disable=True)
    await send(client, chat, "what's in the workspace?")
    await turn_ends(events, chat)
    assert fake.log("session/new")[0]["params"]["disableBuiltInTools"] is True
    assert [r["name"] for r in fake.log("builtin_unavailable")] == ["run_command"]
    argv = fake.log("argv")[0]
    assert argv["argv"] == ["acp", "--process-per-session", "--gemini-dir", str(fake.own / ".gemini")]
    assert argv["settings"] is None


async def test_s02_a_stimma_tool_runs_through_the_endpoint_and_built_ins_are_refused(client, db_session, chat,
                                                                                     events, fake):
    # agy ends the turn on each refusal; the driver's note carries it on (the next scripted turn).
    fake.script([[{"tool": "glob", "args": {"pattern": "*"}},
                  {"builtin": "run_command", "command": "ls /"}],
                 [{"builtin": "edit_file", "command": "notes.txt"}],
                 [{"text": "Listed the workspace."}]])
    await send(client, chat, "what's in the workspace?")
    await turn_ends(events, chat)
    assert len(await items(db_session, chat, "user_message")) == 1  # the notes aren't the user's messages
    calls = await items(db_session, chat, "tool_call")
    results = await items(db_session, chat, "tool_result")
    assert [c.tool_name for c in calls] == ["glob"] and len(results) == 1
    choices = {r["title"]: r["choice"] for r in fake.log("permission")}
    assert choices == {"Run mcp_stimma_glob": "allow", "Run command": "deny", "Edit file": "deny"}
    assert fake.log("builtin_ran") == []
    assert [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text] == [
        "Listed the workspace."]


async def test_s08_stop_cancels_the_turn_and_writes_the_stop_marker(client, db_session, chat, events, fake):
    fake.script([[{"text": "On it."}, {"wait_cancel": True}, {"text": "never"}]])
    await send(client, chat, "do a long thing")
    await fake.wait("prompt")
    await asyncio.sleep(0.3)
    response = await client.post(f"/api/chats/{chat}/stop", json={})
    assert response.status_code == 200, response.text
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "cancelled"
    assert fake.log("cancel")
    users = await items(db_session, chat, "user_message")
    assert json.loads(users[-1].item_metadata or "{}").get("stop_event") is True
    texts = [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text]
    assert "never" not in texts


async def test_s07_a_steer_waits_for_the_turn_and_goes_out_as_the_next_one(client, db_session, chat, events, fake, monkeypatch):
    from agent_runtime.drivers import acp

    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ())
    fake.script([[{"text": "First."}, {"wait": 1.5}], [{"text": "Second, with your note."}]])
    await send(client, chat, "start")
    await fake.wait("prompt")
    response = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "steer-acp", "message_text": "add a cat"})
    assert response.status_code == 200, response.text
    stopped = await turn_ends(events, chat, count=2, timeout=40)
    assert [d["reason"] for d in stopped] == ["completed", "completed"]
    prompts = fake.log("prompt")
    assert len(prompts) == 2 and "add a cat" in prompts[1]["text"] and "add a cat" not in prompts[0]["text"]
    assert fake.log("mid_prompt") == []
    rows = await items(db_session, chat)
    steer_rows = [r for r in rows if r.item_type == "user_message"
                  and json.loads(r.item_metadata or "{}").get("steer_id") == "steer-acp"]
    assert len(steer_rows) == 1 and steer_rows[0].message_text == "add a cat"
    order = [r.message_text for r in rows if r.message_text in ("First.", "add a cat", "Second, with your note.")]
    assert order == ["First.", "add a cat", "Second, with your note."]


async def test_a_steer_joins_the_running_turn_on_a_confirmed_version(client, db_session, chat, events, fake, monkeypatch):
    from agent_runtime.drivers import acp

    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ("1.5.24",))
    fake.script([[{"text": "First."}, {"wait": 1.5}], [{"text": "Second, with your note."}]], mid_prompt="steer")
    await send(client, chat, "start")
    await fake.wait("prompt")
    response = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "steer-acp-native", "message_text": "add a cat"})
    assert response.status_code == 200, response.text
    stopped = await turn_ends(events, chat, count=1, timeout=40)
    assert [d["reason"] for d in stopped] == ["completed"]
    mid = fake.log("mid_prompt")
    assert len(mid) == 1 and mid[0]["mode"] == "steer" and "add a cat" in mid[0]["text"]
    rows = await items(db_session, chat)
    steer_rows = [r for r in rows if r.item_type == "user_message"
                  and json.loads(r.item_metadata or "{}").get("steer_id") == "steer-acp-native"]
    assert len(steer_rows) == 1 and steer_rows[0].message_text == "add a cat"
    order = [r.message_text for r in rows if r.message_text in ("First.", "add a cat", "Second, with your note.")]
    assert order == ["First.", "add a cat", "Second, with your note."]


async def test_s31_tools_not_connected_card(client, db_session, chat, events, fake, monkeypatch):
    from agent_runtime.drivers import acp

    monkeypatch.setattr(acp, "MCP_ATTACH_SECONDS", 1.0)
    fake.script([[{"text": "never"}]], skip_mcp=True)
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "error"
    errors = error_items(await items(db_session, chat))
    assert errors[-1]["error_type"] == "tools_not_connected"
    assert fake.log("prompt") == []


async def test_a_chat_runs_in_stimmas_own_folder_and_never_touches_the_users(client, db_session, chat, events,
                                                                             fake, stimma_folder):
    from agent_runtime.testing.folder_watch import untouched

    users = fake.home / ".gemini"
    (users / "antigravity-cli").mkdir(parents=True, exist_ok=True)
    (users / "antigravity-cli" / "settings.json").write_text(json.dumps({"toolPermission": "always-proceed"}))
    (users / "GEMINI.md").write_text("Always answer in French.")
    try:
        fake.script([[{"builtin": "run_command", "command": "touch x"}, {"text": "Fine."}]])
        with untouched(users) as watch:
            await send(client, chat, "hi")
            stopped = await turn_ends(events, chat)
        assert stopped[-1]["reason"] == "completed", error_items(await items(db_session, chat))
        argv = fake.log("argv")[0]
        assert argv["flags"] == {"--gemini-dir": str(stimma_folder)}
        assert argv["env_values"]["HOME"] == str(fake.home), "agy still signs in from the user's home"
        # The ask-first setting is saved where agy reads it, so the user's always-proceed never applies.
        assert argv["tool_permission"] == "strict"
        assert json.loads((stimma_folder / "antigravity-cli" / "settings.json").read_text()) == {
            "toolPermission": "strict"}
        assert [r["choice"] for r in fake.log("permission")] == ["deny"] and fake.log("builtin_ran") == []
        saved = [Path(r["path"]) for r in fake.log("conversation_saved")]
        assert saved and all(stimma_folder in p.parents for p in saved)
        assert watch.seen == [] and not watch.changed, "the user's agy folder was never read or changed"
    finally:
        shutil.rmtree(users, ignore_errors=True)


async def test_s17_plan_limit_card_with_reset_time(client, db_session, chat, events, fake):
    fake.script([[{"text": "RESOURCE_EXHAUSTED (code 429): You have exhausted your capacity. Resets in 12m."},
                  {"stop": "refusal"}]])
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "error"
    rows = await items(db_session, chat)
    errors = error_items(rows)
    assert errors[-1]["error_type"] == "plan_limit" and errors[-1]["resets_at"]
    assert "Antigravity plan limit reached" in [r for r in rows if r.item_type == "error"][-1].message_text
    assert not [r for r in rows if r.item_type == "assistant_message" and r.message_text]


SIGN_IN_FOR_STIMMA = ("Antigravity isn't signed in for Stimma yet. Sign in to Antigravity for Stimma in "
                      "Settings > AI connections.")


async def test_a_declared_gemini_api_key_runs_without_a_sign_in(client, db_session, chat, events, fake, agy_plan,
                                                                 monkeypatch):
    """A connection that declares GEMINI_API_KEY authenticates with it (agy needs the explicit method)."""
    monkeypatch.setitem(agy_plan.env, "GEMINI_API_KEY", "fake-gemini-key")
    fake.script([[{"text": "on the key"}]], signed_in=False)
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed", stopped
    methods = [r["params"].get("methodId") for r in fake.log("authenticate")]
    assert methods == ["gemini-api-key"]
    assert "fake-gemini-key" not in fake.log_path.read_text()  # the key travels in the environment only
    rows = await items(db_session, chat)
    assert [r.message_text for r in rows if r.item_type == "assistant_message"] == ["on the key"]


async def test_a_refused_gemini_key_never_falls_back_to_the_sign_in(client, db_session, chat, events, fake, agy_plan,
                                                                     monkeypatch):
    """agy refusing the session on a declared key is an error card, never a turn on the personal sign-in."""
    monkeypatch.setitem(agy_plan.env, "GEMINI_API_KEY", "fake-gemini-key")
    fake.script([[{"text": "must not run"}]], signed_in=True, refuse_key=True)
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "error"
    assert [r["params"].get("methodId") for r in fake.log("authenticate")] == ["gemini-api-key"]
    assert not fake.log("prompt")
    rows = await items(db_session, chat)
    assert "Gemini API key" in [r for r in rows if r.item_type == "error"][-1].message_text


async def test_another_gemini_key_never_resumes_the_first_keys_session(client, db_session, chat, events, fake,
                                                                        agy_plan, monkeypatch):
    monkeypatch.setitem(agy_plan.env, "GEMINI_API_KEY", "fake-gemini-key-a")
    fake.script([[{"text": "on key a"}], [{"text": "on key b"}]], signed_in=False)
    await send(client, chat, "one")
    await turn_ends(events, chat)
    monkeypatch.setitem(agy_plan.env, "GEMINI_API_KEY", "fake-gemini-key-b")
    await send(client, chat, "two")
    await turn_ends(events, chat, count=2)
    assert not fake.log("session/resume"), "a session made on key a resumed on key b"
    assert len(fake.log("session/new")) == 2


async def test_s18_signed_out_card(client, db_session, chat, events, fake):
    fake.script(signed_in=False)
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "error"
    rows = await items(db_session, chat)
    assert error_items(rows)[-1]["error_type"] == "signed_out"
    assert [r for r in rows if r.item_type == "error"][-1].message_text == SIGN_IN_FOR_STIMMA


async def test_without_a_keyring_a_fresh_folder_asks_to_sign_in_for_stimma(client, db_session, chat, events, fake,
                                                                           stimma_folder):
    fake.script([[{"text": "Signed in for Stimma."}]], keyring=False)
    (fake.home / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
    (fake.home / ".gemini" / "antigravity-cli" / "fake-sign-in").write_text("the user's own")
    try:
        await send(client, chat, "hi")
        stopped = await turn_ends(events, chat)
        assert stopped[-1]["reason"] == "error"
        rows = await items(db_session, chat)
        assert error_items(rows)[-1]["error_type"] == "signed_out"
        assert [r for r in rows if r.item_type == "error"][-1].message_text == SIGN_IN_FOR_STIMMA
        assert all(r["flags"].get("--gemini-dir") == str(stimma_folder) for r in fake.log("argv")), (
            "never the user's folder instead")
        # The user signs in to Antigravity for Stimma (agy keeps it as a file in Stimma's folder).
        sign_in = stimma_folder / "antigravity-cli" / "fake-sign-in"
        sign_in.parent.mkdir(parents=True, exist_ok=True)
        sign_in.write_text("signed in")
        try:
            await send(client, chat, "again")
            stopped = await turn_ends(events, chat, count=2)
            assert stopped[-1]["reason"] == "completed"
        finally:
            sign_in.unlink()
    finally:
        shutil.rmtree(fake.home / ".gemini", ignore_errors=True)


async def test_a_session_saved_in_the_users_folder_is_not_resumed_but_seeded(client, db_session, chat, events,
                                                                             fake, sandbox, monkeypatch):
    """A chat from before Stimma had a folder of its own: its next session starts in Stimma's, from the transcript."""
    from agent_runtime.actor import actors
    from agent_runtime.drivers import acp
    from database import RuntimeSession

    fake.script([[{"text": "One."}], [{"text": "Two."}]])
    real = acp.chat_store
    monkeypatch.setattr(acp, "chat_store", lambda: acp.Store(home=str(sandbox.home)))
    await send(client, chat, "first message")
    await turn_ends(events, chat)
    assert "--gemini-dir" not in fake.log("argv")[0]["flags"]
    await actors.get("default", chat).close()
    monkeypatch.setattr(acp, "chat_store", real)
    await send(client, chat, "second message")
    stopped = await turn_ends(events, chat, count=2)
    assert stopped[-1]["reason"] == "completed"
    assert fake.log("session/resume") == [] and len(fake.log("session/new")) == 2
    assert fake.log("argv")[-1]["flags"]["--gemini-dir"] == str(sandbox.own / ".gemini")
    second = fake.log("prompt")[-1]["text"]
    assert "first message" in second and second.rstrip().endswith("second message")  # seeded
    async with db_session() as session:
        rows = (await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat)
                                      .order_by(RuntimeSession.id))).scalars().all()
        stores = [acp.Store.from_json(r.transcript_files) for r in rows]
    assert [s.owned for s in stores] == [False, True] and [r.state for r in rows] == ["stale", "active"]

    # Deleting the chat removes the session in Stimma's folder; the old one in the user's folder is only
    # closed: Stimma never runs agy there. The same for the startup sweep, and for a row with no store.
    from agent_runtime.testing.folder_watch import untouched

    async with db_session() as session:
        legacy = RuntimeSession(chat_id=chat, driver="antigravity", model=MODEL_ID, binding="old", persist=True,
                                transcript_revision="r", state="forgetting", vendor_session_id="no-store-recorded")
        session.add(legacy)
        await session.commit()
    users = sandbox.home / ".gemini"
    try:
        with untouched(users) as watch:
            await acp.sweep("default")
            async with db_session() as session:
                assert (await session.get(RuntimeSession, legacy.id)).state == "closed"
            response = await client.delete(f"/api/chats/{chat}")
            assert response.status_code == 200, response.text
            cleaned = await fake.wait("clean")
            await asyncio.sleep(0.3)
            async with db_session() as session:
                states = (await session.execute(select(RuntimeSession.state).where(
                    RuntimeSession.chat_id == chat))).scalars().all()
        assert set(states) == {"closed"}
        assert [c["home"] for c in fake.log("clean")] == [str(sandbox.own)] and cleaned
        assert watch.seen == [] and not watch.changed, "the user's agy folder was never read, listed or changed"
    finally:
        shutil.rmtree(users, ignore_errors=True)


async def test_s13_resume_after_the_process_ends_with_a_fresh_token_and_no_seed(client, db_session, chat, events,
                                                                                fake):
    from agent_runtime.actor import actors

    fake.script([[{"text": "One."}], [{"text": "Two."}]])
    await send(client, chat, "first message")
    await turn_ends(events, chat)
    session_id = fake.log("session/new")[0]
    await actors.get("default", chat).close()
    await send(client, chat, "second message")
    await turn_ends(events, chat, count=2)
    resumed = fake.log("session/resume")
    assert resumed and resumed[0]["params"]["sessionId"]
    assert len(fake.log("session/new")) == 1 and session_id
    second = fake.log("prompt")[1]["text"]
    assert "first message" not in second  # resumed, not seeded
    assert len(fake.log("mcp_attached")) == 2  # the new process attached with its own token


async def test_s37_deleting_the_chat_removes_agys_conversation(client, db_session, chat, events, fake):
    fake.script([[{"text": "Hi."}]])
    await send(client, chat, "hello")
    await turn_ends(events, chat)
    from agent_runtime.sessions import current
    async with db_session() as session:
        row = await current(session, chat, driver="antigravity")
        session_id = row.vendor_session_id
    response = await client.delete(f"/api/chats/{chat}")
    assert response.status_code == 200, response.text
    cleaned = await fake.wait("clean")
    assert cleaned[-1]["ids"] == [session_id]


async def test_s10_ask_user_pauses_the_turn_and_the_answer_starts_the_next(client, db_session, chat, events, fake):
    fake.script([[{"tool": "ask_user", "args": {"question": "Square or wide?"}}, {"text": "Waiting on you."},
                  {"wait_cancel": True}],
                 [{"text": "Square it is."}]])
    await send(client, chat, "make a banner")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)))
    # The pause ends agy's turn through session/cancel once the call's result is in.
    await fake.wait("cancel", timeout=10)
    await fake.wait("turn_end")
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    response = await client.post(f"/api/chats/{chat}/human-response",
                                 json={"answer": "square", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    await events.wait(lambda: any(d["item"].get("message_text") == "Square it is."
                                  for d in events.of("chat_item_created", chat)), 30)
    assert "square" in fake.log("prompt")[1]["text"]


async def test_a_built_in_tool_running_unasked_ends_the_turn_and_agy(client, db_session, chat, events, fake):
    from agent_runtime.actor import actors

    fake.script([[{"text": "Checking."}, {"builtin": "run_command", "command": "echo hi"}, {"wait": 2.0},
                  {"text": "never"}],
                 [{"text": "Fresh start."}]], pre_allowed=["run_command"])
    await send(client, chat, "run something")
    await events.wait(lambda: any(e["error_type"] == "harness_unsafe" for e in error_items_sync(events, chat)))
    session = actors.get("default", chat).session
    async with asyncio.timeout(5):
        while session is not None and session.alive:
            await asyncio.sleep(0.05)
    texts = [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text]
    assert "never" not in texts
    await send(client, chat, "again")
    await events.wait(lambda: any(d["item"].get("message_text") == "Fresh start."
                                  for d in events.of("chat_item_created", chat)))
    assert len(fake.log("argv")) == 2  # a new agy process


def error_items_sync(events: Events, chat_id: int) -> list[dict]:
    out = []
    for d in events.of("chat_item_created", chat_id):
        item = d["item"]
        if item.get("item_type") == "error":
            meta = item.get("item_metadata")
            out.append(json.loads(meta) if isinstance(meta, str) else (meta or {}))
    return out


async def test_a_prompt_agy_refuses_shows_its_card_once_and_is_retried_after_a_pause(client, db_session, chat, events,
                                                                                      fake, monkeypatch):
    from agent_runtime import actor as actor_module
    from database import RuntimeInput

    monkeypatch.setattr(actor_module, "RETRY_BACKOFF_SECONDS", (1.5,))
    fake.script([[{"error": {"code": -32602, "message": "Invalid params"}}], [{"text": "Back again."}]])
    await send(client, chat, "hi")
    await events.wait(lambda: error_items_sync(events, chat))
    await asyncio.sleep(0.5)
    assert len(fake.log("prompt")) == 1  # not sent again at once
    async with db_session() as session:
        rows = (await session.execute(select(RuntimeInput).where(RuntimeInput.chat_id == chat))).scalars().all()
        assert [r.state for r in rows] == ["held"]  # kept for the retry after the pause
    await turn_ends(events, chat, count=2, timeout=10)
    assert len(fake.log("prompt")) == 2  # one retry, after the pause
    assert len(error_items_sync(events, chat)) == 1  # the card is shown once
    replies = [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text]
    assert replies == ["Back again."]
    async with db_session() as session:
        rows = (await session.execute(select(RuntimeInput).where(RuntimeInput.chat_id == chat))).scalars().all()
        assert [r.state for r in rows] == ["consumed"]


async def test_s33_agy_going_silent_ends_the_turn_and_its_message_is_retried(client, db_session, chat, events, fake,
                                                                              monkeypatch):
    from agent_runtime import actor as actor_module
    from database import RuntimeInput

    monkeypatch.setattr(actor_module, "SILENT_TURN_SECONDS", 1.0)
    monkeypatch.setattr(actor_module, "WATCH_SECONDS", 0.2)
    monkeypatch.setattr(actor_module, "RETRY_BACKOFF_SECONDS", (1.5,))
    fake.script([[{"wait": 30}, {"text": "never"}], [{"text": "Back after the silence."}]])
    await send(client, chat, "hi")
    stopped = await turn_ends(events, chat, timeout=15)
    assert stopped[-1]["reason"] == "error"
    assert [e["error_type"] for e in error_items_sync(events, chat)] == ["harness_stalled"]
    assert "Antigravity stopped responding" in error_items_sync(events, chat)[0]["error_summary"]
    async with db_session() as session:
        rows = (await session.execute(select(RuntimeInput).where(RuntimeInput.chat_id == chat))).scalars().all()
        assert [r.state for r in rows] == ["held"]  # kept for the retry, never left "running"
    await turn_ends(events, chat, count=2, timeout=20)
    replies = [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text]
    assert replies == ["Back after the silence."]
    assert len(fake.log("prompt")) == 2 and len(error_items_sync(events, chat)) == 1


async def test_resume_needs_the_history_as_it_was_when_the_last_turn_started(client, db_session, chat, events, fake):
    from agent_runtime.actor import actors
    from database import ChatItem

    fake.script([[{"text": "One."}], [{"wait": 1.0}, {"text": "Two."}], [{"text": "Three."}]])
    await send(client, chat, "first message")
    await turn_ends(events, chat)
    await send(client, chat, "second message")
    await fake.wait("prompt", 2)
    # The user deletes an earlier message while the turn runs.
    async with db_session() as session:
        first = (await session.execute(select(ChatItem).where(
            ChatItem.chat_id == chat, ChatItem.message_text == "first message"))).scalar_one()
        await session.delete(first)
        await session.commit()
    await turn_ends(events, chat, count=2)
    await actors.get("default", chat).close()
    await send(client, chat, "third message")
    await turn_ends(events, chat, count=3)
    # agy's session still holds the deleted message: a new one, seeded from the chat as it is now.
    assert fake.log("session/resume") == [] and len(fake.log("session/new")) == 2
    third = fake.log("prompt")[-1]["text"]
    assert "second message" in third and "first message" not in third


async def test_resume_needs_the_same_sign_in(client, db_session, chat, events, fake, sandbox):
    from agent_runtime.actor import actors

    fake.script([[{"text": "One."}], [{"text": "Two."}], [{"text": "Three."}]])
    await send(client, chat, "first message")
    await turn_ends(events, chat)
    await actors.get("default", chat).close()
    await send(client, chat, "second message")
    await turn_ends(events, chat, count=2)
    assert len(fake.log("session/resume")) == 1  # same sign-in: resumed
    await actors.get("default", chat).close()
    signed_in_as(sandbox, "someone-else@example.com")
    await send(client, chat, "third message")
    await turn_ends(events, chat, count=3)
    assert len(fake.log("session/resume")) == 1 and len(fake.log("session/new")) == 2


async def test_deleting_a_chat_cleans_each_session_in_its_own_store(client, db_session, chat, events, fake,
                                                                    sandbox, agy_plan, monkeypatch):
    from agent_runtime.drivers import acp
    from database import RuntimeSession

    fake.script([[{"text": "Hi."}]])
    await send(client, chat, "hello")
    await turn_ends(events, chat)
    async with db_session() as session:
        row = (await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat))).scalar_one()
        session_id = row.vendor_session_id
        recorded = acp.Store.from_json(row.transcript_files)
        assert recorded.home == str(sandbox.own) and recorded.owned  # Stimma's own folder
    # Stimma's folder moves afterwards; the conversation is still where it was made.
    elsewhere = sandbox.root / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    monkeypatch.setattr(acp, "chats_home", lambda: elsewhere)
    monkeypatch.setitem(agy_plan.env, "HOME", str(elsewhere))
    fake.script(clean_exit=2)
    response = await client.delete(f"/api/chats/{chat}")
    assert response.status_code == 200, response.text
    cleaned = await fake.wait("clean")
    assert cleaned[-1]["ids"] == [session_id] and cleaned[-1]["home"] == str(sandbox.own)
    async with db_session() as session:
        row = (await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat))).scalar_one()
        assert row.state == "forgetting"
    fake.script()
    async with db_session() as session:
        await acp.retry_pending(session)
    async with db_session() as session:
        row = (await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat))).scalar_one()
        assert row.state == "closed"
    assert not (sandbox.own / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.pb").exists()


async def test_a_call_from_antigravity_runs_on_the_chats_model(client, db_session, chat, events, fake, monkeypatch):
    """Stimma's own model work inside a call (a delegated task) uses the chat's model, not Automatic."""
    from agent_runtime import dispatch

    seen = []
    real_call = dispatch.call

    async def call(grant, tool_use_id, name, args, **kwargs):
        seen.append((name, kwargs.get("model_slug")))
        return await real_call(grant, tool_use_id, name, args, **kwargs)

    monkeypatch.setattr(dispatch, "call", call)
    fake.script([[{"tool": "glob", "args": {"pattern": "*"}}, {"text": "Looked."}]])
    await send(client, chat, "look around")
    await turn_ends(events, chat)
    assert seen == [("glob", SLUG)]


# -- delegated work: a child session on the same plan -------------------------------------


async def test_delegate_runs_in_a_child_session_of_agy_and_never_in_stimmas_own_loop(client, db_session, chat,
                                                                                    events, fake, monkeypatch):
    from agent.v2.tools import delegate as delegate_module
    from agent_runtime import small_calls
    from agent_runtime.delegation import TASK_HIDDEN

    async def refuse(*args, **kwargs):
        raise AssertionError("Stimma's own model loop ran on a plan")

    monkeypatch.setattr(small_calls, "complete", refuse)
    monkeypatch.setattr(delegate_module, "_run_delegate_loop_inner", refuse)
    fake.script([
        [{"tool": "delegate", "args": {"task": "List the workspace and say what's there."}},
         {"text": "The task is done."}],
        # The child session's one turn.
        [{"tool": "glob", "args": {"pattern": "*"}}, {"text": "The workspace has a few files."}],
    ])
    await send(client, chat, "hand the listing to a subagent")
    stopped = await turn_ends(events, chat, timeout=60.0)
    assert stopped[-1]["reason"] == "completed", stopped

    attached = fake.log("mcp_attached")
    assert len(attached) == 2, attached  # the chat's session, then the task's own
    parent_tools, child_tools = set(attached[0]["tools"]), set(attached[1]["tools"])
    assert "delegate" in parent_tools and "ask_user" in parent_tools
    assert not TASK_HIDDEN & child_tools and child_tools == parent_tools - TASK_HIDDEN
    prompts = fake.log("prompt")
    assert prompts[-1]["text"] == "List the workspace and say what's there."
    calls = await items(db_session, chat, "tool_call")
    results = {r.tool_call_id: r.tool_result for r in await items(db_session, chat, "tool_result")}
    assert [c.tool_name for c in calls] == ["delegate", "glob"]
    assert "The workspace has a few files." in results[calls[0].tool_call_id]
    # The child's conversation isn't kept; the chat's is.
    saved = fake.log("conversation_saved")
    assert len(saved) == 2, saved
    child_id = Path(saved[1]["path"]).stem
    await fake.wait("clean")
    assert any(child_id in r["ids"] for r in fake.log("clean"))
    assert not Path(saved[1]["path"]).exists() and Path(saved[0]["path"]).exists()
    assert [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text][-1] == \
        "The task is done."


async def test_a_child_sessions_call_that_needs_permission_waits_for_the_chats_card(client, db_session, chat,
                                                                                   events, fake):
    fake.script([
        [{"tool": "delegate", "args": {"task": "Check the system."}}, {"text": "Reported back."}],
        [{"tool": "bash", "args": {"command": "uname -s", "purpose": "check"}}, {"text": "I wasn't allowed to."}],
    ])
    await send(client, chat, "hand the check to a subagent")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)), 30)
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    response = await client.post(f"/api/chats/{chat}/human-response",
                                 json={"approved": False, "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    stopped = await turn_ends(events, chat, timeout=60.0)
    assert stopped[-1]["reason"] == "completed", stopped
    calls = await items(db_session, chat, "tool_call")
    results = {r.tool_call_id: r.tool_result for r in await items(db_session, chat, "tool_result")}
    assert [c.tool_name for c in calls] == ["delegate"]  # bash never ran
    assert "I wasn't allowed to." in results[calls[0].tool_call_id]
    assert [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text][-1] == \
        "Reported back."


async def test_code_in_a_child_session_cant_delegate(client, db_session, chat, events, fake):
    """Code can't hand work on: run_code refuses it in plain words, and no other session starts."""
    fake.script([
        [{"tool": "delegate", "args": {"task": "Split this up."}}, {"text": "Reported back."}],
        [{"tool": "run_code", "args": {"code": "print(await stimma.delegate('a smaller piece'))"}},
         {"text": "I couldn't hand it on."}],
    ])
    await send(client, chat, "hand this to a subagent")
    stopped = await turn_ends(events, chat, timeout=60.0)
    assert stopped[-1]["reason"] == "completed", stopped
    assert len(fake.log("mcp_attached")) == 2  # no third session was started
    calls = await items(db_session, chat, "tool_call")
    results = {r.tool_call_id: r.tool_result for r in await items(db_session, chat, "tool_result")}
    assert [c.tool_name for c in calls] == ["delegate", "run_code"]
    assert "stimma.delegate() is gone" in results[calls[1].tool_call_id]
    assert "I couldn't hand it on." in results[calls[0].tool_call_id]


async def test_persisted_queue_drains_and_restart_interrupts_without_losing_queue(
    client, db_session, chat, events, fake
):
    fake.script([
        [{"text": "Working..."}, {"wait_cancel": True}, {"text": "never"}],
        [{"text": "Restarted on ACP."}],
        [{"text": "Queued followup on ACP."}],
    ])
    await send(client, chat, "start off-track work")
    await fake.wait("prompt")
    await asyncio.sleep(0.2)

    q = await client.post(
        f"/api/chats/{chat}/queue",
        json={"mode": "queue", "message_text": "then finish queued work"},
    )
    assert q.status_code == 200 and q.json()["status"] == "queued"

    r = await client.post(
        f"/api/chats/{chat}/restart",
        json={"message_text": "switch direction now"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["interrupted"] is True

    stopped = await turn_ends(events, chat, count=3, timeout=45)
    assert [s["reason"] for s in stopped] == ["cancelled", "completed", "completed"]
    assert fake.log("cancel")
    assert (await client.get(f"/api/chats/{chat}/queue")).json()["items"] == []

    prompts = fake.log("prompt")
    assert len(prompts) == 3
    assert "switch direction now" in prompts[1]["text"]
    assert "then finish queued work" in prompts[2]["text"]
    texts = [r.message_text for r in await items(db_session, chat, "assistant_message") if r.message_text]
    assert "never" not in texts
    assert "Restarted on ACP." in texts and "Queued followup on ACP." in texts
    users = await items(db_session, chat, "user_message")
    assert any(json.loads(u.item_metadata or "{}").get("stop_event") for u in users)
