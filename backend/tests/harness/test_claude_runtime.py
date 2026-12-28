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
    root = Path(tempfile.mkdtemp(prefix="claude-runtime-"))
    (root / "home").mkdir()
    (root / "config").mkdir()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module")
def claude_plan(test_app, fake_server, sandbox):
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
                              env={"ANTHROPIC_BASE_URL": fake_server.base_url, "ANTHROPIC_API_KEY": FAKE_API_KEY,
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


async def test_plain_reply_and_every_tool_with_its_schema(client, db_session, chat, events, fake):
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
                if f["function"]["name"] not in ("finish", "delegate")}
    # Every tool arrives at turn 1 with its full schema (nothing deferred behind a search).
    # Claude Code adds one stub of its own and its Agent tool (Stimma's subagents take
    # the place of delegate); nothing else.
    assert set(offered) - {"DeferredToolPlaceholder", "Agent"} == {q(n) for n in expected}, \
        sorted(set(offered) ^ {q(n) for n in expected})
    assert "Agent" in offered and q("delegate") not in offered
    for name, function in expected.items():
        assert offered[q(name)]["input_schema"].get("properties") == function["parameters"].get("properties"), name
    assert "hi there" in request.user_texts()[-1]
    assert "<stimma-context v=1>" in request.raw


async def test_a_chat_session_start_spends_no_request_naming_itself(client, db_session, chat, events, fake):
    """A new chat session makes only the turn's own model request: it has a name, so Claude Code doesn't ask for one."""
    before = len(fake.model_requests())
    fake.script(Reply(text="Named already."))
    await send(client, chat, "a first message in a new session")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed", stopped
    # Claude Code names an unnamed session with a model request of its own, during or right after the turn.
    fake.wait_for(lambda f: len(f.model_requests()) > before + 1, timeout=3.0)
    made = fake.model_requests()[before:]
    assert [r.main for r in made] == [True], [r.raw[:160] for r in made]
    assert not fake.find("naming a coding session")


async def test_tool_call_lands_as_items(client, db_session, chat, events, fake):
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


async def test_image_from_a_tool_reaches_the_model(client, db_session, chat, events, fake):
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


async def test_launch_path_keeps_inherited_and_personal_settings_out(client, db_session, chat, events, fake,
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


SLOW_CODE = "import asyncio\nawait asyncio.sleep({seconds})\nprint('slept {seconds}')"


async def wait_until(predicate, timeout: float = 30.0) -> None:
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(0.1)


async def jobs(db_session, chat_id: int):
    from database import RuntimeJob

    async with db_session() as session:
        return list((await session.execute(select(RuntimeJob).where(RuntimeJob.chat_id == chat_id)
                                           .order_by(RuntimeJob.id))).scalars().all())


async def running_tool(db_session, chat_id: int, name: str):
    async def check():
        return any(j.tool_name == name and j.state == "running" for j in await jobs(db_session, chat_id))
    try:
        await wait_until(check, 60)
    except TimeoutError:
        from agent_runtime.mcp.endpoint import endpoint
        print("ENDPOINT:", endpoint.events[-8:])
        from agent_runtime.actor import actors
        actor = actors.existing("default", chat_id)
        if actor and actor.task:
            for frame in actor.task.get_stack(limit=30):
                print("STACK:", frame.f_code.co_filename.split("backend/")[-1], frame.f_lineno, frame.f_code.co_name)
        print("JOBS:", [(j.tool_name, j.state, j.receipt) for j in await jobs(db_session, chat_id)])
        print("ITEMS:", [(i.item_type, (i.message_text or i.tool_result or "")[:200]) for i in await items(db_session, chat_id)])
        raise


async def test_steer_mid_tool_is_delivered_once_as_the_users_words(client, db_session, chat, events, fake):
    steer = new_canary("steer")
    fake.script(Reply(tool_calls=[ToolCall(q("run_code"), {"code": SLOW_CODE.format(seconds=2)})]),
                Reply(text="Done, and noted your message."))
    await send(client, chat, "run the slow step")
    await running_tool(db_session, chat, "run_code")
    response = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "steer-1", "message_text": steer})
    assert response.status_code == 200, response.text
    again = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "steer-1", "message_text": steer})
    assert again.status_code == 200
    await turn_ends(events, chat)
    users = [i for i in await items(db_session, chat, "user_message")]
    steered = [u for u in users if steer in (u.message_text or "")]
    assert len(steered) == 1, [u.message_text for u in users]
    assert json.loads(steered[0].item_metadata)["steer_id"] == "steer-1"
    carrying = fake.find(steer)
    assert carrying, "the steer reached the model"
    # Delivered in the running turn, at the tool boundary, and only once.
    assert sum(r.raw.count(steer) > 0 for r in carrying[:1]) == 1
    calls = await items(db_session, chat, "tool_result")
    assert any("slept 2" in (c.tool_result or "") for c in calls), "the steer didn't cancel the running tool"


async def test_steer_while_idle_is_refused(client, chat):
    response = await client.post(f"/api/chats/{chat}/steer", json={"steer_id": "late", "message_text": "hi"})
    assert response.status_code == 409


async def test_stop_cancels_the_running_tool_and_leaves_no_open_cards(client, db_session, chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall(q("run_code"), {"code": SLOW_CODE.format(seconds=30)})]),
                Reply(text="after stop"))
    await send(client, chat, "run the long step")
    await running_tool(db_session, chat, "run_code")
    response = await client.post(f"/api/chats/{chat}/stop", json={})
    assert response.status_code == 200
    stopped = events.of("agent_stopped", chat)
    assert stopped and stopped[-1]["reason"] == "cancelled"

    async def settled():
        return all(j.state != "running" for j in await jobs(db_session, chat))
    await wait_until(settled, 15)
    job = [j for j in await jobs(db_session, chat) if j.tool_name == "run_code"][0]
    assert job.state == "cancelled" and job.decision == "kill"
    users = await items(db_session, chat, "user_message")
    assert json.loads(users[-1].item_metadata or "{}").get("stop_event")
    # Nothing new runs after Stop until the user writes again.
    await asyncio.sleep(1)
    assert len(events.of("agent_started", chat)) == 1


async def test_stop_keep_generating_detaches(client, db_session, chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall(q("run_code"), {"code": SLOW_CODE.format(seconds=4)})]),
                Reply(text="noted"))
    await send(client, chat, "run the long step")
    await running_tool(db_session, chat, "run_code")
    await client.post(f"/api/chats/{chat}/stop", json={"keep_generating": True})

    async def detached():
        return any(j.state == "detached" and j.bg_id for j in await jobs(db_session, chat))
    await wait_until(detached, 15)

    # Its result comes back as a notification, queued for the next turn (Stop suppresses the wake).
    from database import RuntimeInput

    async def noted():
        async with db_session() as session:
            rows = (await session.execute(select(RuntimeInput).where(
                RuntimeInput.chat_id == chat, RuntimeInput.kind == "notification"))).scalars().all()
            return bool(rows)
    await wait_until(noted, 20)


async def test_ask_user_survives_losing_the_actor_and_the_answer_starts_the_turn(client, db_session, chat, events,
                                                                                    fake):
    from agent_runtime.actor import actors

    fake.script(Reply(tool_calls=[ToolCall(q("ask_user"), {"question": "Square or wide?"})]))
    await send(client, chat, "make a banner")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)))
    await asyncio.sleep(1)
    # The backend "restarts": the actor and its Claude Code process are gone.
    actor = actors.existing("default", chat)
    await actor.close()
    actors._actors.pop(("default", chat), None)

    fake.clear_script()
    fake.script(Reply(text="Square it is."))
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    response = await client.post(f"/api/chats/{chat}/human-response",
                                 json={"answer": "square", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    await events.wait(lambda: any(d["item"].get("message_text") == "Square it is."
                                  for d in events.of("chat_item_created", chat)), 60)
    assert fake.find("square")
    results = await items(db_session, chat, "tool_result")
    assert any("square" in (r.tool_result or "") for r in results)


async def test_gated_bash_refuses_its_sibling_and_runs_exactly_the_approved_call(client, db_session, chat, events,
                                                                                    fake):
    command = "uname -s && echo approved-run"
    fake.script(Reply(tool_calls=[ToolCall(q("bash"), {"command": command, "purpose": "check python"}),
                                  ToolCall(q("write_file"), {"file_path": "sibling.txt", "content": "x"})]),
                Reply(text="paused"))
    await send(client, chat, "check python")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)))
    await asyncio.sleep(3)
    from agent.v2.workspace import get_workspace_dir
    assert not (Path(get_workspace_dir(chat, None)) / "sibling.txt").exists(), "the sibling ran during the pause"
    # Claude Code runs side-effecting calls one at a time, so the sibling is
    # either refused at the barrier or canceled by the pause's interrupt.
    assert not [j for j in await jobs(db_session, chat) if j.tool_name == "write_file" and j.state != "refused"]

    fake.clear_script()
    fake.script(Reply(text="Python works."))
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    response = await client.post(f"/api/chats/{chat}/human-response",
                                 json={"approved": True, "scope": "once", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    try:
        await events.wait(lambda: any(d["item"].get("message_text") == "Python works."
                                      for d in events.of("chat_item_created", chat)), 60)
    except TimeoutError:
        from agent_runtime.actor import actors
        from database import RuntimeInput, RuntimePause
        async with db_session() as session:
            print("INPUTS:", [(r.kind, r.state, r.payload) for r in (await session.execute(
                select(RuntimeInput).where(RuntimeInput.chat_id == chat))).scalars()])
            print("PAUSES:", [(r.kind, r.state) for r in (await session.execute(
                select(RuntimePause).where(RuntimePause.chat_id == chat))).scalars()])
        print("JOBS:", [(j.tool_name, j.state) for j in await jobs(db_session, chat)])
        print("EVENTS:", [(e, str(d)[:120]) for e, d in events.items[-12:]])
        actor = actors.existing("default", chat)
        if actor and actor.task and not actor.task.done():
            for frame in actor.task.get_stack(limit=30):
                print("STACK:", frame.f_code.co_filename.split("backend/")[-1], frame.f_lineno, frame.f_code.co_name)
        raise
    ran = [j for j in await jobs(db_session, chat) if j.tool_name == "bash" and j.state == "done"]
    assert len(ran) == 1 and json.loads(ran[0].args_json)["command"] == command
    assert fake.find("approved-run")


async def test_deny_ends_the_run(client, db_session, chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall(q("bash"), {"command": "uname -s", "purpose": "x"})]))
    await send(client, chat, "check")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)))
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    before = len(fake.main_requests())
    await client.post(f"/api/chats/{chat}/human-response", json={"approved": False, "request_item_id": request["id"]})
    await asyncio.sleep(2)
    assert len(fake.main_requests()) == before
    assert not [j for j in await jobs(db_session, chat) if j.tool_name == "bash" and j.state == "done"]


async def test_a_lost_process_or_token_resumes_with_a_fresh_token(client, db_session, chat, events, fake):
    from agent_runtime.actor import actors
    from agent_runtime.mcp.endpoint import endpoint
    from agent_runtime.mcp.grants import grants

    marker = new_canary("first")
    fake.script(Reply(text=f"first answer {marker}"))
    await send(client, chat, "one")
    await turn_ends(events, chat)
    actor = actors.existing("default", chat)
    first_session, first_grant = actor.session.session_id, actor.grant

    # The token stops working between turns (a warm session).
    grants.revoke_chat("default", chat)
    fake.script(Reply(tool_calls=[ToolCall(q("glob"), {"pattern": "*"})]), Reply(text="two"))
    await send(client, chat, "two")
    await turn_ends(events, chat, 2)
    assert actor.grant.grant_id != first_grant.grant_id
    assert {"initialize", "tools/list", "tools/call"} <= endpoint.attached(actor.grant.grant_id)
    assert actor.session.session_id == first_session, "resumed, not a new session"

    # The Claude Code process dies.
    await actor.session.close()
    fake.script(Reply(text="three"))
    await send(client, chat, "three")
    await turn_ends(events, chat, 3)
    assert actor.session.session_id == first_session
    assert fake.main_requests()[-1].contains(marker), "the resumed history reached the model"


async def test_three_chats_at_once(client, db_session, claude_plan, endpoint_port, events, fake):
    from agent_runtime.actor import actors
    from database import Chat

    async with db_session() as session:
        rows = [Chat(name=f"parallel {n}", model_slug=SLUG) for n in range(3)]
        session.add_all(rows)
        await session.commit()
        ids = [r.id for r in rows]
    markers = {chat_id: new_canary(f"chat{chat_id}") for chat_id in ids}

    def respond(request):
        for chat_id, marker in markers.items():
            if request.contains(marker):
                return Reply(text=f"reply {marker}")
        return Reply(text="?")

    fake.script(respond, respond, respond)
    try:
        for chat_id in ids:
            await send(client, chat_id, f"hello {markers[chat_id]}")
        for chat_id in ids:
            await turn_ends(events, chat_id)
        for chat_id in ids:
            replies = [i.message_text for i in await items(db_session, chat_id, "assistant_message")]
            assert replies == [f"reply {markers[chat_id]}"], replies
    finally:
        for chat_id in ids:
            await actors.forget("default", chat_id)


async def test_a_session_without_exactly_our_tools_fails_with_a_card(client, db_session, chat, events, fake,
                                                                         monkeypatch):
    from agent_runtime import actor as actor_module
    from agent_runtime.mcp import tools as mcp_tools

    real = mcp_tools.chat_tool_names
    monkeypatch.setattr(mcp_tools, "chat_tool_names",
                        lambda scope, hidden=frozenset(), **kw: real(scope, hidden, **kw) + ["a_tool_that_isnt_there"])
    fake.script(Reply(text="answered without the expected tools"))
    await send(client, chat, "hello")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "error"
    errors = [i for i in await items(db_session, chat, "error")]
    assert json.loads(errors[-1].item_metadata)["error_type"] == "tools_not_connected"
    assert not await items(db_session, chat, "assistant_message"), "no reply lands without the tools"
    assert actor_module.actors.existing("default", chat).session is None


async def test_deleting_the_chat_removes_its_transcript(client, db_session, chat, events, fake, sandbox):
    from claude_agent_sdk import project_key_for_directory

    from agent.v2.workspace import get_workspace_dir

    fake.script(Reply(text="kept for a moment"))
    await send(client, chat, "hello")
    await turn_ends(events, chat)
    folder = sandbox / "config" / "projects" / project_key_for_directory(str(get_workspace_dir(chat, None)))
    neighbor = folder / "someone-elses-session.jsonl"
    await wait_until(lambda: _exists(folder, "*.jsonl"), 10)
    neighbor.write_text("{}\n")
    response = await client.delete(f"/api/chats/{chat}")
    assert response.status_code == 200
    left = sorted(p.name for p in folder.iterdir())
    assert left == [neighbor.name], left


async def _exists_async(folder: Path, pattern: str) -> bool:
    return folder.exists() and any(folder.glob(pattern))


def _exists(folder: Path, pattern: str):
    return _exists_async(folder, pattern)


async def test_a_token_reaches_only_its_own_chat_and_session(db_session, chat, endpoint_port):
    import httpx

    from agent_runtime.mcp.grants import grants

    async with db_session() as session:
        from database import Chat
        other = Chat(name="other", model_slug=SLUG)
        session.add(other)
        await session.commit()
        other_id = other.id
    token_a, grant_a = grants.issue_chat(profile_id="default", chat_id=chat, workspace_dir="/tmp", tool_scope="agent")
    token_b, grant_b = grants.issue_chat(profile_id="default", chat_id=other_id, workspace_dir="/tmp",
                                         tool_scope="agent")
    url = f"http://127.0.0.1:{endpoint_port}/agent-mcp/"
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=10) as http:
        opened = await http.post(url, json=init, headers={**headers, "Authorization": f"Bearer {token_a}"})
        assert opened.status_code == 200
        session_a = opened.headers["mcp-session-id"]
        listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        stolen = await http.post(url, json=listing, headers={**headers, "Authorization": f"Bearer {token_b}",
                                                              "mcp-session-id": session_a})
        assert stolen.status_code == 404, "another grant can't use chat A's session"
        unknown = await http.post(url, json=init, headers={**headers, "Authorization": "Bearer nope"})
        assert unknown.status_code == 401
        grants.revoke_chat("default", chat)
        revoked = await http.post(url, json=listing, headers={**headers, "Authorization": f"Bearer {token_a}",
                                                               "mcp-session-id": session_a})
        assert revoked.status_code == 401
    grants.revoke_chat("default", other_id)


async def test_a_retried_call_returns_its_receipt_and_runs_once(db_session, chat, claude_plan):
    from agent_runtime import dispatch
    from agent_runtime.mcp.grants import grants
    from agent.v2.workspace import get_workspace_dir

    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    _, grant = grants.issue_chat(profile_id="default", chat_id=chat, workspace_dir=str(workspace), tool_scope="agent")
    args = {"file_path": "once.txt", "content": "one"}
    first = await dispatch.call(grant, "toolu_retry_1", "write_file", args)
    (workspace / "once.txt").write_text("changed by the user")
    second = await dispatch.call(grant, "toolu_retry_1", "write_file", args)
    assert first.content == second.content
    assert (workspace / "once.txt").read_text() == "changed by the user", "the retry didn't run the tool again"
    results = await items(db_session, chat, "tool_result")
    assert len([r for r in results if r.tool_call_id == "toolu_retry_1"]) == 1
    grants.revoke_chat("default", chat)


async def test_finished_background_work_is_told_to_the_agent_that_started_it(db_session, chat, claude_plan):
    from dataclasses import replace

    from agent.v2.workspace import get_workspace_dir
    from agent_runtime import chats, dispatch, inputs
    from agent_runtime.mcp.grants import grants

    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "a.txt").write_text("hello")
    _, grant = grants.issue_chat(profile_id="default", chat_id=chat, workspace_dir=str(workspace), tool_scope="agent")
    async with db_session() as session:
        chats.add_notification(session, chat, {"text": "The clips are ready.", "task": {"id": "bg-1"}})
        await session.commit()

    def text(receipt):
        return " ".join(c.get("text", "") for c in receipt.content)

    # A helper at work in the same chat doesn't take the report.
    helper = await dispatch.call(replace(grant, child=True), "toolu_helper_1", "read_file", {"file_path": "a.txt"})
    assert "hello" in text(helper) and "clips are ready" not in text(helper)
    mine = await dispatch.call(grant, "toolu_mine_1", "read_file", {"file_path": "a.txt"})
    assert "hello" in text(mine) and "clips are ready" in text(mine)
    async with db_session() as session:
        assert not await inputs.queued(session, chat, kinds=("notification",))
    grants.revoke_chat("default", chat)


async def test_deleting_the_last_turn_reseeds_without_it(client, db_session, chat, events, fake):
    from agent_runtime.actor import actors

    kept, dropped = new_canary("kept"), new_canary("dropped")
    fake.script(Reply(text="first reply"))
    await send(client, chat, f"one {kept}")
    await turn_ends(events, chat)
    fake.script(Reply(text="second reply"))
    second = await send(client, chat, f"two {dropped}")
    await turn_ends(events, chat, 2)
    first_session = actors.existing("default", chat).session.session_id

    response = await client.post(f"/api/chats/{chat}/items/{second['id']}/delete-from-here")
    assert response.status_code == 200, response.text
    fake.script(Reply(text="third reply"))
    await send(client, chat, "three")
    await turn_ends(events, chat, 3)
    last = fake.main_requests()[-1]
    assert last.contains(kept), "the kept history reached the new session"
    assert not last.contains(dropped), "the deleted turn did not"
    assert actors.existing("default", chat).session.session_id != first_session


async def test_a_flow_chat_runs_on_claude_with_the_flow_tools(client, db_session, claude_plan, endpoint_port, events,
                                                               fake):
    from agent.v2.tools_registry import get_tools_schema
    from agent_runtime.actor import actors
    from agent_runtime.routing import is_runtime_chat
    from database import Chat

    flow = (await client.post("/api/flows", json={"name": "Claude flow"})).json()
    async with db_session() as session:
        row = Chat(name="Flow chat", model_slug=SLUG, flow_id=flow["id"])
        session.add(row)
        await session.commit()
        chat_id = row.id
        assert await is_runtime_chat(session, row)
    try:
        before = len(fake.main_requests())
        fake.script(Reply(text="Flow ready."))
        await send(client, chat_id, "build the flow")
        stopped = await turn_ends(events, chat_id)
        assert stopped[-1]["reason"] == "completed", stopped
        assert [i.message_text for i in await items(db_session, chat_id, "assistant_message")] == ["Flow ready."]
        request = fake.main_requests()[before]
        offered = {t["name"] for t in request.body["tools"]} - {"DeferredToolPlaceholder", "Agent"}
        expected = {q(f["function"]["name"]) for f in get_tools_schema("flow")
                    if f["function"]["name"] not in ("finish", "delegate")}
        assert offered == expected, sorted(offered ^ expected)
        assert q("flow_update") in offered and q("run_code") not in offered
    finally:
        await actors.forget("default", chat_id)


async def test_a_first_turn_that_stalls_leaves_nothing_behind(client, db_session, chat, events, fake, sandbox,
                                                              monkeypatch):
    """Claude goes silent on the chat's first turn: its session is recorded before it closes, so the
    retry starts afresh and deleting the chat removes both transcripts."""
    from claude_agent_sdk import project_key_for_directory

    from agent.v2.workspace import get_workspace_dir
    from agent_runtime import actor as actor_module
    from database import RuntimeSession

    monkeypatch.setattr(actor_module, "SILENT_TURN_SECONDS", 2.0)
    monkeypatch.setattr(actor_module, "WATCH_SECONDS", 0.2)
    monkeypatch.setattr(actor_module, "RETRY_BACKOFF_SECONDS", (1.5,))
    fake.script(Reply(text="Too late.", delay=10), Reply(text="Answered on the retry."))
    await send(client, chat, "hello")
    stopped = await turn_ends(events, chat, timeout=40)
    assert stopped[-1]["reason"] == "error"
    async with db_session() as session:
        rows = (await session.execute(select(RuntimeSession).where(RuntimeSession.chat_id == chat))).scalars().all()
    stalled = [r for r in rows if r.vendor_session_id]
    assert stalled, "the stalled session is recorded"
    assert stalled[-1].transcript_revision == "stalled", "and never resumed"
    first_session = stalled[-1].vendor_session_id
    assert any(first_session in path for path in json.loads(stalled[-1].transcript_files))
    await turn_ends(events, chat, count=2, timeout=60)
    folder = sandbox / "config" / "projects" / project_key_for_directory(str(get_workspace_dir(chat, None)))
    await wait_until(lambda: _exists(folder, "*.jsonl"), 10)
    response = await client.delete(f"/api/chats/{chat}")
    assert response.status_code == 200
    left = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
    assert left == [], left


async def test_a_call_from_claude_runs_on_the_chats_model(client, db_session, chat, events, fake, monkeypatch):
    """Stimma's own model work inside a call (a delegated task) uses the chat's model, not Automatic."""
    from agent_runtime import dispatch

    seen = []
    real_call = dispatch.call

    async def call(grant, tool_use_id, name, args, **kwargs):
        seen.append((name, kwargs.get("model_slug")))
        return await real_call(grant, tool_use_id, name, args, **kwargs)

    monkeypatch.setattr(dispatch, "call", call)
    fake.script(Reply(tool_calls=[ToolCall(q("glob"), {"pattern": "*.txt"})]), Reply(text="Looked."))
    await send(client, chat, "look around")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed"
    assert seen == [("glob", SLUG)]


# -- delegated work: Claude Code's own subagents ------------------------------------------


def _no_stimma_loop(monkeypatch):
    """Stimma's own delegate loop and small calls must not run for a delegated task on a plan."""
    from agent.v2.tools import delegate as delegate_module
    from agent_runtime import small_calls

    async def refuse(*args, **kwargs):
        raise AssertionError("Stimma's own model loop ran on a plan")

    monkeypatch.setattr(small_calls, "complete", refuse)
    monkeypatch.setattr(delegate_module, "_run_delegate_loop_inner", refuse)


def _subagent_requests(fake):
    return [r for r in fake.main_requests() if "## Delegated task" in r.system_text()]


async def test_a_subagent_does_delegated_work_with_stimmas_tools_only(client, db_session, chat, events, fake,
                                                                       monkeypatch):
    from agent.v2.workspace import get_workspace_dir
    from agent_runtime.delegation import GENERAL, TASK_HIDDEN
    from agent_runtime.mcp.tools import chat_tool_names

    _no_stimma_loop(monkeypatch)
    workspace = Path(get_workspace_dir(chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("the secret word is teal\n")
    before = len(fake.main_requests())
    fake.script(
        Reply(tool_calls=[ToolCall("Agent", {"description": "Read the notes",
                                             "prompt": "Read notes.txt and say what it says.",
                                             "subagent_type": GENERAL})]),
        Reply(tool_calls=[ToolCall(q("read_file"), {"file_path": "notes.txt"})]),
        Reply(text="The note says teal."),
        Reply(text="Done: the note says teal."),
    )
    await send(client, chat, "have a subagent read notes.txt")
    stopped = await turn_ends(events, chat)
    assert stopped[-1]["reason"] == "completed", stopped

    main = fake.main_requests()[before]
    assert "Agent" in main.tool_names() and q("delegate") not in main.tool_names()
    subagent = _subagent_requests(fake)
    assert subagent, "the subagent never asked the model"
    assert "delegate_task" in main.system_text() and "delegate_task" not in subagent[0].system_text()
    expected = {q(n) for n in chat_tool_names("agent", TASK_HIDDEN)}
    assert set(subagent[0].tool_names()) - {"DeferredToolPlaceholder"} == expected, \
        sorted(set(subagent[0].tool_names()) ^ expected)
    assert not {"Agent", "Bash", "Read", "Write", "WebFetch"} & set(subagent[0].tool_names())
    # The subagent's call went through Stimma's own call path, as a call of the chat.
    calls = await items(db_session, chat, "tool_call")
    assert [c.tool_name for c in calls][-1:] == ["read_file"]
    assert "teal" in fake.main_requests()[-1].raw  # the subagent's reply came back to the main agent
    assert [i.message_text for i in await items(db_session, chat, "assistant_message")][-1] == \
        "Done: the note says teal."


async def test_a_subagent_call_that_needs_permission_asks_the_chat(client, db_session, chat, events, fake,
                                                                    monkeypatch):
    from agent_runtime.delegation import GENERAL

    _no_stimma_loop(monkeypatch)
    fake.script(
        Reply(tool_calls=[ToolCall("Agent", {"description": "Check the system",
                                             "prompt": "Run uname -s.", "subagent_type": GENERAL})]),
        Reply(tool_calls=[ToolCall(q("bash"), {"command": "uname -s", "purpose": "check"})]),
        Reply(text="paused"),
    )
    await send(client, chat, "have a subagent check the system")
    await events.wait(lambda: any(d["item"].get("item_type") == "hitl_request"
                                  for d in events.of("chat_item_created", chat)))
    assert _subagent_requests(fake)
    request = [d["item"] for d in events.of("chat_item_created", chat) if d["item"]["item_type"] == "hitl_request"][-1]
    fake.clear_script()
    await client.post(f"/api/chats/{chat}/human-response", json={"approved": False, "request_item_id": request["id"]})
    await asyncio.sleep(2)
    assert not [j for j in await jobs(db_session, chat) if j.tool_name == "bash" and j.state == "done"]


async def test_persisted_queue_drains_and_restart_interrupts_without_losing_queue(
    client, db_session, chat, events, fake
):
    first = new_canary("claude-restart")
    queued_next = new_canary("claude-queued")
    fake.script(
        Reply(tool_calls=[ToolCall(q("run_code"), {"code": SLOW_CODE.format(seconds=30)})]),
        Reply(text="Restarted on Claude."),
        Reply(text="Queued followup on Claude."),
    )
    await send(client, chat, "run the slow claude step")
    await running_tool(db_session, chat, "run_code")

    queued_resp = await client.post(
        f"/api/chats/{chat}/queue",
        json={"mode": "queue", "message_text": queued_next},
    )
    assert queued_resp.status_code == 200 and queued_resp.json()["status"] == "queued"

    r = await client.post(
        f"/api/chats/{chat}/restart",
        json={"message_text": first},
    )
    assert r.status_code == 200, r.text
    assert r.json()["interrupted"] is True

    stopped = await turn_ends(events, chat, count=3, timeout=60)
    assert [s["reason"] for s in stopped] == ["cancelled", "completed", "completed"]
    assert (await client.get(f"/api/chats/{chat}/queue")).json()["items"] == []
    assert fake.find(first)
    assert fake.find(queued_next)
    users = await items(db_session, chat, "user_message")
    assert any(json.loads(u.item_metadata or "{}").get("stop_event") for u in users)
    assert sum(1 for u in users if first in (u.message_text or "")) == 1
    assert sum(1 for u in users if queued_next in (u.message_text or "")) == 1
    assistant_texts = [i.message_text for i in await items(db_session, chat, "assistant_message") if i.message_text]
    assert "Restarted on Claude." in assistant_texts
    assert "Queued followup on Claude." in assistant_texts
