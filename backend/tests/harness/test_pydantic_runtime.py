"""The chat runtime on models Stimma drives itself: Pydantic AI in process, scripted fake model, real chat routes.

Layer 2. A chat whose Agent model is an API key, a local server or the
ChatGPT plan runs through the runtime: the message route queues the input,
the chat's actor runs the turn in process, every tool call goes through the
same dispatch the MCP endpoint uses, and the turn lands as ordinary chat
items. Each wire format the transport speaks is covered: Chat Completions (a
local server), Responses (an OpenAI key) and the ChatGPT plan's streamed
Responses (its sign-in token stubbed; no plan traffic).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools, new_canary

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

WIRES = {
    # wire: (provider kind, model id)
    "chat": ("local", "fake-local"),
    "responses": ("openai", "fake-gpt"),
    "chatgpt": ("chatgpt", "fake-plan"),
}
# Connections only some tests use (not run through every test like WIRES).
EXTRA_WIRES = {"anthropic": ("anthropic", "fake-claude")}
SLOW_CODE = "import asyncio\nawait asyncio.sleep({seconds})\nprint('slept {seconds}')"


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int) -> list[dict]:
        return [d for e, d in self.items if e == event and d.get("chat_id") == chat_id]

    def created(self, chat_id: int, item_type: str) -> list[dict]:
        return [d["item"] for d in self.of("chat_item_created", chat_id) if d["item"].get("item_type") == item_type]

    async def wait(self, predicate, timeout: float = 60.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


@pytest.fixture(scope="module")
def fake_server():
    with FakeModelServer(main_filter=has_tools, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture
def fake(fake_server):
    from agent_runtime.drivers import pydantic_ai

    fake_server.clear_script()
    pydantic_ai.CONTEXT_CAPS.clear()  # a window one test's server reported never shrinks another's
    pydantic_ai.IMAGE_CAPS.clear()
    yield fake_server
    fake_server.clear_script()
    pydantic_ai.CONTEXT_CAPS.clear()
    pydantic_ai.IMAGE_CAPS.clear()


def provider_entry(wire: str, base_url: str):
    from config import LLMProviderConfig, LLMProviderModelConfig

    kind, model_id = {**WIRES, **EXTRA_WIRES}[wire]
    model = LLMProviderModelConfig(id=f"{wire}-test:{model_id}", model_id=model_id, name=model_id,
                                   max_context_tokens=64_000, content_policy_enabled=False,
                                   input_modalities=["text", "image"])
    return LLMProviderConfig(id=f"{wire}-test", kind=kind, name=f"{wire} test", base_url=base_url,
                             api_key=None if kind == "chatgpt" else "sk-fake-key", models=[model])


@pytest.fixture(scope="module")
def providers(test_app, fake_server):
    """One connection per wire format, all pointed at the fake model."""
    import chatgpt_auth
    from config import get_settings

    settings = get_settings()
    # The plan's address is fixed to OpenAI's API; tests stand the fake server in for it.
    pinned = (chatgpt_auth.API_BASE_URL, chatgpt_auth.RESPONSES_URL)
    chatgpt_auth.API_BASE_URL = fake_server.openai_base_url.rstrip("/")
    chatgpt_auth.RESPONSES_URL = f"{chatgpt_auth.API_BASE_URL}/responses"
    entries = [provider_entry(w, fake_server.openai_base_url) for w in [*WIRES, *EXTRA_WIRES]]
    ids = {e.id for e in entries}
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids] + entries
    original = chatgpt_auth.get_access_token

    async def token(force_refresh: bool = False):
        return "plan-token-for-tests"

    chatgpt_auth.get_access_token = token
    # Model slugs must resolve to the entries above, whatever the catalog says.
    for entry in entries:
        entry.models[0].id = f"{entry.id}:{entry.models[0].model_id}"
    yield {e.id.removesuffix("-test"): e for e in entries}
    chatgpt_auth.get_access_token = original
    chatgpt_auth.API_BASE_URL, chatgpt_auth.RESPONSES_URL = pinned
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids]


@pytest_asyncio.fixture(loop_scope="module")
async def events(monkeypatch):
    from utils.websocket import ws_manager

    recorder = Events()
    monkeypatch.setattr(ws_manager, "broadcast", recorder.broadcast)
    return recorder


async def new_chat(db_session, slug: str) -> int:
    from database import Chat

    async with db_session() as session:
        row = Chat(name="Runtime check", model_slug=slug)
        session.add(row)
        await session.commit()
        return row.id


@pytest_asyncio.fixture(loop_scope="module", params=list(WIRES))
async def chat(request, db_session, providers):
    from agent_runtime.actor import actors

    entry = providers[request.param]
    chat_id = await new_chat(db_session, entry.models[0].id)
    chat_id_wire = (chat_id, request.param)
    yield chat_id_wire
    await actors.forget("default", chat_id)


@pytest_asyncio.fixture(loop_scope="module")
async def local_chat(db_session, providers):
    from agent_runtime.actor import actors

    chat_id = await new_chat(db_session, providers["chat"].models[0].id)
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


async def jobs(db_session, chat_id: int):
    from database import RuntimeJob

    async with db_session() as session:
        return list((await session.execute(select(RuntimeJob).where(RuntimeJob.chat_id == chat_id)
                                           .order_by(RuntimeJob.id))).scalars().all())


async def wait_until(predicate, timeout: float = 30.0) -> None:
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(0.05)


async def running_tool(db_session, chat_id: int, name: str):
    async def check():
        return any(j.tool_name == name and j.state == "running" for j in await jobs(db_session, chat_id))
    await wait_until(check, 60)


async def turn_ends(events: Events, chat_id: int, count: int = 1, timeout: float = 60.0) -> list[dict]:
    await events.wait(lambda: len(events.of("agent_stopped", chat_id)) >= count, timeout)
    return events.of("agent_stopped", chat_id)


def replies(events: Events, chat_id: int) -> list[str]:
    return [i.get("message_text") for i in events.created(chat_id, "assistant_message") if i.get("message_text")]


def meta(item: dict) -> dict:
    data = item.get("item_metadata")
    return json.loads(data) if isinstance(data, str) else (data or {})


def wire_of(fake, wire: str) -> str:
    return {"chat": "chat", "responses": "responses", "chatgpt": "responses"}[wire]


# ---------------------------------------------------------------------------


async def test_plain_reply_offers_every_tool_with_its_schema(client, db_session, chat, events, fake):
    from agent.v2.tools_registry import get_tools_schema

    chat_id, wire = chat
    before = len(fake.main_requests())
    fake.script(Reply(text="Hello from the runtime.", input_tokens=120, output_tokens=7))
    await send(client, chat_id, "hi there")
    stopped = await turn_ends(events, chat_id)
    assert stopped[-1]["reason"] == "completed", stopped
    assert [i.message_text for i in await items(db_session, chat_id, "assistant_message")] == ["Hello from the runtime."]
    usage = events.of("llm_usage", chat_id)[-1]
    assert usage["completion_tokens"] == 7 and usage["context_tokens"] > 0, usage

    request = fake.main_requests()[before]
    assert request.api == wire_of(fake, wire)
    expected = {f["function"]["name"] for f in get_tools_schema("agent")}
    assert set(request.tool_names()) == expected and "finish" in expected
    assert "hi there" in request.user_texts()[-1]
    assert "<stimma-context v=" in request.raw
    if wire == "chatgpt":
        assert request.headers.get("authorization", "").endswith("plan-token-for-tests") or request.stream
        assert request.body.get("store") is False and request.stream


async def test_tool_call_lands_as_items_and_its_result_reaches_the_model(client, db_session, chat, events, fake):
    from agent.v2.workspace import get_workspace_dir

    chat_id, _ = chat
    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("the secret word is teal\n")
    fake.script(Reply(text="Reading it.", tool_calls=[ToolCall("read_file", {"file_path": "notes.txt"})]),
                Reply(text="It says teal."))
    await send(client, chat_id, "read notes.txt")
    stopped = await turn_ends(events, chat_id)
    assert stopped[-1]["reason"] == "completed"
    calls = await items(db_session, chat_id, "tool_call")
    results = await items(db_session, chat_id, "tool_result")
    assert [c.tool_name for c in calls] == ["read_file"]
    assert results and "teal" in results[0].tool_result
    assert calls[0].tool_call_id == results[0].tool_call_id
    sent = fake.main_requests()[-1].tool_results()
    assert sent and "teal" in sent[0]["text"]
    assert replies(events, chat_id) == ["Reading it.", "It says teal."]
    assert [j.state for j in await jobs(db_session, chat_id)] == ["done"]


async def test_calls_that_change_things_run_one_at_a_time_in_order(client, db_session, local_chat, events, fake):
    first, second = new_canary("first"), new_canary("second")
    code = "import asyncio\nawait asyncio.sleep(1.5)\nprint('{}')"
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": code.format(first)}),
                                  ToolCall("run_code", {"code": code.format(second)})]),
                Reply(text="both done"))
    loop = asyncio.get_running_loop()
    started = loop.time()
    await send(client, local_chat, "two in a row")
    await turn_ends(events, local_chat)
    assert loop.time() - started >= 3, "the two calls overlapped"
    results = [r.tool_result or "" for r in await items(db_session, local_chat, "tool_result")]
    assert [first in r for r in results[-2:]] == [True, False] and second in results[-1], results
    # Each call's result follows its own call.
    kinds = [(i.item_type, i.tool_call_id) for i in await items(db_session, local_chat)
             if i.item_type in ("tool_call", "tool_result")]
    assert [k for k, _ in kinds[-4:]] == ["tool_call", "tool_result", "tool_call", "tool_result"], kinds


async def test_only_tools_that_read_run_side_by_side(local_chat):
    from agent_runtime.actor import actors
    from agent_runtime.drivers.pydantic_ai import PydanticSession
    from agent_runtime.mcp.tools import READ_ONLY

    session = PydanticSession(profile_id="default", chat_id=local_chat, grant=None, route=None, tool_scope="agent")
    agent = session._agent_for_session()
    tools = agent._function_toolset.tools
    side_by_side = {name for name, tool in tools.items() if not tool.sequential}
    assert side_by_side == READ_ONLY & set(tools), side_by_side
    assert tools["run_code"].sequential and tools["bash"].sequential and tools["write_file"].sequential
    await actors.forget("default", local_chat)


async def test_image_from_a_tool_reaches_the_model(client, db_session, chat, events, fake):
    from PIL import Image

    from agent.v2.workspace import get_workspace_dir

    chat_id, _ = chat
    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), (200, 30, 30)).save(workspace / "red.png")
    fake.script(Reply(tool_calls=[ToolCall("view_image", {"path": "red.png"})]), Reply(text="A red frame."))
    await send(client, chat_id, "look at red.png")
    await turn_ends(events, chat_id)
    request = fake.main_requests()[-1]
    assert request.raw.count("data:image/jpeg;base64,") + request.raw.count('"image_url"') >= 1, request.raw[:2000]


def _image_parts(request) -> int:
    return sum(1 for m in request.body["messages"] if isinstance(m.get("content"), list)
               for p in m["content"] if isinstance(p, dict) and p.get("type") == "image_url")


def _pictures(chat_id: int, names: list[str]) -> None:
    from PIL import Image

    from agent.v2.workspace import get_workspace_dir

    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    for n, name in enumerate(names):
        Image.new("RGB", (32, 32), (40 * n % 255, 90, 160)).save(workspace / name)


async def test_history_and_this_turn_together_stay_within_the_image_cap(client, db_session, local_chat, events, fake):
    from agent_runtime.drivers.pydantic_ai import MAX_TAIL_IMAGES

    # Earlier turns keep their newest images and this turn keeps its own; a local server
    # (vLLM --limit-mm-per-prompt) rejects the whole request if the sum passes its limit.
    names = [f"pic{n}.png" for n in range(MAX_TAIL_IMAGES + 3)]
    _pictures(local_chat, names)
    first, rest = names[:4], names[4:]
    fake.script(Reply(tool_calls=[ToolCall("view_image", {"path": n}) for n in first]), Reply(text="Seen."))
    await send(client, local_chat, "look at the first pictures")
    await turn_ends(events, local_chat)
    before = len(fake.main_requests())
    fake.script(Reply(tool_calls=[ToolCall("view_image", {"path": n}) for n in rest]), Reply(text="Seen too."))
    await send(client, local_chat, "now the rest")
    stopped = await turn_ends(events, local_chat, 2)
    assert stopped[-1]["reason"] == "completed", stopped
    requests = fake.main_requests()[before:]
    assert _image_parts(requests[-1]) == MAX_TAIL_IMAGES, [_image_parts(r) for r in requests]
    assert all(_image_parts(r) <= MAX_TAIL_IMAGES for r in requests)
    # What stands in for the others doesn't send the model back to look at them all again.
    sent = json.dumps(requests[-1].body)
    assert f"your newest {MAX_TAIL_IMAGES} pictures stay in view" in sent and "view it again" not in sent


async def test_a_server_image_limit_is_learned_and_the_request_sent_again(client, db_session, local_chat, events,
                                                                          fake):
    from agent_runtime.drivers import pydantic_ai

    _pictures(local_chat, ["a.png", "b.png"])
    fake.script(Reply(tool_calls=[ToolCall("view_image", {"path": "a.png"}), ToolCall("view_image", {"path": "b.png"})]),
                Reply(fault="error", status=400, error_type="BadRequestError",
                      error_message="At most 1 image(s) may be provided in one prompt. (parameter=image)"),
                Reply(text="Both seen."))
    await send(client, local_chat, "look at both")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed", stopped
    assert replies(events, local_chat)[-1] == "Both seen."
    assert _image_parts(fake.main_requests()[-2]) == 2 and _image_parts(fake.main_requests()[-1]) == 1
    assert list(pydantic_ai.IMAGE_CAPS.values()) == [1]


async def test_next_turn_replays_the_history_from_chat_items(client, db_session, local_chat, events, fake):
    first, second = new_canary("first"), new_canary("second")
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*"})]), Reply(text=f"noted {first}"))
    await send(client, local_chat, f"remember {first}")
    await turn_ends(events, local_chat)
    fake.script(Reply(text="ok"))
    await send(client, local_chat, f"and {second}")
    await turn_ends(events, local_chat, 2)
    request = fake.main_requests()[-1]
    messages = request.body["messages"]
    roles = [m["role"] for m in messages]
    assert roles[0] == "system" and "tool" in roles
    assert first in json.dumps(messages) and second in messages[-1]["content"]
    # The finished call is history, not a new call.
    assert sum(1 for j in await jobs(db_session, local_chat) if j.tool_name == "glob") == 1


async def test_steer_mid_tool_joins_the_next_step_once(client, db_session, local_chat, events, fake):
    steer = new_canary("steer")
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=2)})]),
                Reply(text="Done, and noted your message."))
    await send(client, local_chat, "run the slow step")
    await running_tool(db_session, local_chat, "run_code")
    response = await client.post(f"/api/chats/{local_chat}/steer", json={"steer_id": "steer-1", "message_text": steer})
    assert response.status_code == 200, response.text
    again = await client.post(f"/api/chats/{local_chat}/steer", json={"steer_id": "steer-1", "message_text": steer})
    assert again.status_code == 200
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed"
    users = await items(db_session, local_chat, "user_message")
    steered = [u for u in users if steer in (u.message_text or "")]
    assert len(steered) == 1, [u.message_text for u in users]
    assert json.loads(steered[0].item_metadata)["steer_id"] == "steer-1"
    carrying = fake.find(steer)
    assert len(carrying) == 1, "delivered once, in the step after the tool"
    messages = carrying[0].body["messages"]
    assert messages[-2]["role"] == "tool" and steer in messages[-1]["content"]
    results = await items(db_session, local_chat, "tool_result")
    assert any("slept 2" in (r.tool_result or "") for r in results), "the steer didn't cancel the running tool"
    assert len(events.of("agent_started", local_chat)) == 1


async def test_steer_during_the_final_answer_opens_one_more_step(client, db_session, local_chat, events, fake):
    import threading

    hold = threading.Event()
    steer = new_canary("late")
    fake.script(Reply(text="First answer.", hold=hold), Reply(text="Second answer, with your note."))
    await send(client, local_chat, "answer me")

    async def held():
        return fake.pending() == 1
    await wait_until(held, 30)  # (fake.wait_for would block this loop, where the driver runs)
    await asyncio.sleep(0.2)
    response = await client.post(f"/api/chats/{local_chat}/steer", json={"steer_id": "late-1", "message_text": steer})
    assert response.status_code == 200
    hold.set()
    await turn_ends(events, local_chat)
    assert replies(events, local_chat) == ["First answer.", "Second answer, with your note."]
    assert len(fake.find(steer)) == 1
    assert len(events.of("agent_started", local_chat)) == 1


async def test_steer_while_idle_is_refused(client, local_chat):
    response = await client.post(f"/api/chats/{local_chat}/steer", json={"steer_id": "idle", "message_text": "hi"})
    assert response.status_code == 409


async def test_stop_cancels_the_running_tool(client, db_session, local_chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=30)})]),
                Reply(text="after stop"))
    await send(client, local_chat, "run the long step")
    await running_tool(db_session, local_chat, "run_code")
    requests_before = len(fake.main_requests())
    response = await client.post(f"/api/chats/{local_chat}/stop", json={})
    assert response.status_code == 200
    stopped = events.of("agent_stopped", local_chat)
    assert stopped and stopped[-1]["reason"] == "cancelled"

    async def settled():
        return all(j.state != "running" for j in await jobs(db_session, local_chat))
    try:
        await wait_until(settled, 15)
    except TimeoutError:
        from agent_runtime.ledger import ledger
        print("JOBS", [(j.id, j.tool_name, j.state, j.decision) for j in await jobs(db_session, local_chat)])
        for run in ledger.running_for_chat(("default", local_chat)):
            print("RUNNING", run.job_id, run.task.done())
            for frame in run.task.get_stack(limit=40):
                print("STACK:", frame.f_code.co_filename.split("backend/")[-1], frame.f_lineno, frame.f_code.co_name)
        raise
    job = [j for j in await jobs(db_session, local_chat) if j.tool_name == "run_code"][0]
    assert job.state == "cancelled" and job.decision == "kill"
    users = await items(db_session, local_chat, "user_message")
    assert json.loads(users[-1].item_metadata or "{}").get("stop_event")
    await asyncio.sleep(1)
    assert len(fake.main_requests()) == requests_before, "the model was asked again after Stop"
    assert len(events.of("agent_started", local_chat)) == 1


async def test_stop_keep_generating_detaches(client, db_session, local_chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=3)})]), Reply(text="noted"))
    await send(client, local_chat, "run the long step")
    await running_tool(db_session, local_chat, "run_code")
    await client.post(f"/api/chats/{local_chat}/stop", json={"keep_generating": True})

    async def detached():
        return any(j.state == "detached" and j.bg_id for j in await jobs(db_session, local_chat))
    await wait_until(detached, 15)
    from database import RuntimeInput

    async def noted():
        async with db_session() as session:
            return bool((await session.execute(select(RuntimeInput).where(
                RuntimeInput.chat_id == local_chat, RuntimeInput.kind == "notification"))).scalars().all())
    await wait_until(noted, 20)
    # Wait for the notification's wake turn to finish before tearing down, so
    # deliver_notification cannot race actors.forget and consume the next test's script.
    await events.wait(lambda: "noted" in replies(events, local_chat), 20)


async def test_ask_user_ends_the_turn_and_the_answer_starts_the_next(client, db_session, local_chat, events, fake):
    from agent_runtime.actor import actors

    fake.script(Reply(tool_calls=[ToolCall("ask_user", {"question": "Square or wide?", "content": "BANNER COPY: Hi."})]),
                Reply(text="never asked"))
    await send(client, local_chat, "make a banner")
    await events.wait(lambda: bool(events.created(local_chat, "hitl_request")))
    assert "BANNER COPY: Hi." in replies(events, local_chat), "what the question is about is on screen"
    await asyncio.sleep(1)
    assert len(fake.main_requests()) and fake.pending() == 1, "the model was asked again while the card was up"
    # The backend "restarts": the actor is gone.
    actor = actors.existing("default", local_chat)
    await actor.close()
    actors._actors.pop(("default", local_chat), None)

    fake.clear_script()
    fake.script(Reply(text="Square it is."))
    request = events.created(local_chat, "hitl_request")[-1]
    response = await client.post(f"/api/chats/{local_chat}/human-response",
                                 json={"answer": "square", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    await events.wait(lambda: "Square it is." in replies(events, local_chat), 60)
    last = fake.main_requests()[-1]
    assert "square" in json.dumps(last.body["messages"][-1])
    # The question and its answer are paired in the replayed history.
    roles = [m["role"] for m in last.body["messages"]]
    assert "tool" in roles
    assert "BANNER COPY: Hi." in json.dumps(last.body["messages"]), "the model still knows what it asked about"


async def test_gated_bash_refuses_its_sibling_and_runs_exactly_the_approved_call(client, db_session, local_chat,
                                                                                 events, fake):
    from agent.v2.workspace import get_workspace_dir

    command = "uname -s && echo approved-run"
    fake.script(Reply(tool_calls=[ToolCall("bash", {"command": command, "purpose": "check"}),
                                  ToolCall("write_file", {"file_path": "sibling.txt", "content": "x"})]),
                Reply(text="paused"))
    await send(client, local_chat, "check the shell")
    await events.wait(lambda: bool(events.created(local_chat, "hitl_request")))
    await asyncio.sleep(1.5)
    assert fake.pending() == 1, "the model was asked again while the card was up"
    # Calls run one at a time: the sibling after the gated call never starts (or is refused).
    written = [j for j in await jobs(db_session, local_chat) if j.tool_name == "write_file"]
    assert all(j.state == "refused" for j in written), [j.state for j in written]
    assert not (Path(get_workspace_dir(local_chat, None)) / "sibling.txt").exists()

    fake.clear_script()
    fake.script(Reply(text="Shell works."))
    request = events.created(local_chat, "hitl_request")[-1]
    response = await client.post(f"/api/chats/{local_chat}/human-response",
                                 json={"approved": True, "scope": "once", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    await events.wait(lambda: "Shell works." in replies(events, local_chat), 60)
    ran = [j for j in await jobs(db_session, local_chat) if j.tool_name == "bash" and j.state == "done"]
    assert len(ran) == 1 and json.loads(ran[0].args_json)["command"] == command
    assert fake.find("approved-run")
    assert Path(get_workspace_dir(local_chat, None)).exists()


async def test_an_mcp_tool_runs_once_approved_and_always_allow_is_saved(client, test_app, db_session, local_chat,
                                                                        events, fake, monkeypatch):
    from mcp_client import service
    from mcp_client.routes import router
    from tests.helpers.mcp_servers import http_server

    test_app.include_router(router)
    monkeypatch.setattr(service.SecretTokenStore, "_store", lambda self: None)
    monkeypatch.setattr(service.SecretTokenStore, "_fallback", lambda self: None)
    with http_server() as push:
        added = await client.post("/api/mcp/servers", json={
            "name": "Phone", "connection": {"transport": "http", "url": push.url, "token": push.token}})
        assert added.status_code == 200, added.text
        call = {"action": "call", "server": "Phone", "tool": "send", "arguments": {"text": "Done"}}
        fake.script(Reply(tool_calls=[ToolCall("mcp", call)]))
        await send(client, local_chat, "message my phone when you finish")
        await events.wait(lambda: bool(events.created(local_chat, "hitl_request")))
        assert "send(text: string" in json.dumps(fake.main_requests()[-1].body), "the chat wasn't told about the tool"
        assert push.calls == []

        fake.clear_script()
        fake.script(Reply(tool_calls=[ToolCall("mcp", {**call, "arguments": {"text": "Again"}})]),
                    Reply(text="Both sent."))
        request = events.created(local_chat, "hitl_request")[-1]
        response = await client.post(f"/api/chats/{local_chat}/human-response",
                                     json={"approved": True, "scope": "always", "request_item_id": request["id"]})
        assert response.status_code == 200, response.text
        await events.wait(lambda: "Both sent." in replies(events, local_chat), 60)
        assert push.calls == [("send", {"text": "Done"}), ("send", {"text": "Again"})]
        assert len(events.created(local_chat, "hitl_request")) == 1
        [server] = (await client.get("/api/mcp/servers")).json()["servers"]
        assert server["tools"][0]["mode"] == "allow"
        await client.delete(f"/api/mcp/servers/{server['id']}")


async def test_deny_ends_the_run(client, db_session, local_chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall("bash", {"command": "uname -s", "purpose": "x"})]))
    await send(client, local_chat, "check")
    await events.wait(lambda: bool(events.created(local_chat, "hitl_request")))
    request = events.created(local_chat, "hitl_request")[-1]
    before = len(fake.main_requests())
    await client.post(f"/api/chats/{local_chat}/human-response", json={"approved": False, "request_item_id": request["id"]})
    await asyncio.sleep(1.5)
    assert len(fake.main_requests()) == before
    assert not [j for j in await jobs(db_session, local_chat) if j.tool_name == "bash" and j.state == "done"]


# -- S32: local-model repair ---------------------------------------------------------


async def test_s32_torn_markup_becomes_a_real_call(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="torn", tool_calls=[ToolCall("glob", {"pattern": "*.txt"})]), Reply(text="Listed."))
    await send(client, local_chat, "list text files")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed"
    assert [c.tool_name for c in await items(db_session, local_chat, "tool_call")] == ["glob"]
    assert replies(events, local_chat) == ["Listed."]
    assert not any("<tool_call>" in r for r in replies(events, local_chat))


async def test_s32_string_arguments_are_decoded(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="bad_args", tool_calls=[ToolCall("glob", {"pattern": "*.md"})]), Reply(text="ok"))
    await send(client, local_chat, "list markdown")
    await turn_ends(events, local_chat)
    calls = await items(db_session, local_chat, "tool_call")
    assert [c.tool_name for c in calls] == ["glob"]
    assert json.loads(calls[0].tool_args)["pattern"] == "*.md"


async def test_s32_empty_reply_gets_one_nudge(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="empty"), Reply(text="Here you go."))
    await send(client, local_chat, "say something")
    await turn_ends(events, local_chat)
    assert replies(events, local_chat) == ["Here you go."]
    assert "produced no message and no tool call" in fake.main_requests()[-1].raw


async def test_s32_empty_twice_pauses_with_a_note(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="empty"), Reply(fault="empty"), Reply(text="never"))
    await send(client, local_chat, "say something")
    await turn_ends(events, local_chat)
    assert replies(events, local_chat) == ["The model stopped responding before I could finish, so I've paused here. "
                                           "Tell me to continue and I'll pick up from the work already done."]
    assert fake.pending() == 1


async def test_s32_truncated_reply_is_continued(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="truncated", text="A long answer that runs out of room right in the"),
                Reply(text="middle, finished."))
    await send(client, local_chat, "write a lot")
    await turn_ends(events, local_chat)
    texts = replies(events, local_chat)
    assert texts[-1] == "middle, finished." and len(texts) == 2
    assert "reached the output limit" in fake.main_requests()[-1].raw


async def test_s32_truncated_call_is_not_run(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="truncated", tool_calls=[ToolCall("write_file", {"file_path": "a.txt",
                                                                              "content": "x" * 200})]),
                Reply(text="I'll split it."))
    await send(client, local_chat, "write it")
    await turn_ends(events, local_chat)
    assert not [j for j in await jobs(db_session, local_chat) if j.tool_name == "write_file"]
    assert "cut off at the output limit" in fake.main_requests()[-1].raw


async def test_s32_provider_error_is_a_typed_card(client, db_session, local_chat, events, fake):
    fake.script(Reply(fault="error", status=401, error_message="bad key"))
    await send(client, local_chat, "hello")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "error"
    card = events.created(local_chat, "error")[-1]
    assert meta(card)["error_type"] == "provider_invalid_key"


async def test_a_provider_rejection_shows_the_provider_message_in_details(client, db_session, local_chat, events,
                                                                         fake):
    fake.script(Reply(fault="error", status=400, error_type="BadRequestError",
                      error_message="Unsupported value for parameter frobnicate."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    card = events.created(local_chat, "error")[-1]
    assert "Unsupported value for parameter frobnicate." in meta(card)["raw_error"], meta(card)


async def test_s32_dropped_stream_retries_or_fails_cleanly(client, db_session, providers, events, fake):
    # Only the ChatGPT plan's route streams; a stream that ends early is sent again whole.
    chat_id = await new_chat(db_session, providers["chatgpt"].models[0].id)
    fake.script(Reply(fault="drop", text="half"), Reply(text="Recovered."), Reply(text="Recovered."),
                Reply(text="Recovered."))
    await send(client, chat_id, "hello")
    stopped = await turn_ends(events, chat_id)
    assert stopped[-1]["reason"] in ("completed", "error")
    if stopped[-1]["reason"] == "completed":
        assert replies(events, chat_id)[-1] == "Recovered."
    else:
        assert events.created(chat_id, "error")


async def test_context_overflow_is_a_typed_card(client, db_session, local_chat, events, fake):
    from agent_runtime.drivers import pydantic_ai

    # A smaller window than the connection's setting is learned and the request fitted to it once;
    # overflowing the learned window too is the card.
    overflow = Reply(fault="error", status=400, error_type="invalid_request_error",
                     error_message="This model's maximum context length is 8192 tokens.")
    before = len(fake.main_requests())
    fake.script(overflow, overflow)
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    card = events.created(local_chat, "error")[-1]
    assert meta(card)["error_type"] == "context_overflow"
    assert len(fake.main_requests()) - before == 2
    assert 8192 in pydantic_ai.CONTEXT_CAPS.values()


@pytest.fixture
def big_reasoner(providers):
    """The local connection as a 1M-window model reasoning at high effort."""
    from config import LLMReasoningConfig

    model = providers["chat"].models[0]
    saved = (model.max_context_tokens, model.reasoning)
    model.max_context_tokens = 1_048_576
    model.reasoning = LLMReasoningConfig(mode="optional", levels=["off", "high"], default="high",
                                         quick_task="off", control="openai_effort",
                                         wire_levels={"off": "none", "high": "high"})
    yield model
    model.max_context_tokens, model.reasoning = saved


def _sent_max_tokens(request) -> int:
    return request.body.get("max_tokens") or request.body.get("max_completion_tokens")


async def test_a_reply_that_runs_out_while_thinking_asks_again_with_more_room(
        client, db_session, local_chat, events, fake, big_reasoner):
    before = len(fake.main_requests())
    fake.script(Reply(thinking="still working it out", fault="truncated"), Reply(text="Done."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    sent = [_sent_max_tokens(r) for r in fake.main_requests()[before:]]
    # An eighth of the server's whole window, though prompts fit the clamped 256k; then 15%.
    assert sent == [131_072, 157_286]
    assert replies(events, local_chat)[-1] == "Done."


async def test_a_server_enforcing_less_than_it_advertises_is_learned(
        client, db_session, local_chat, events, fake, big_reasoner):
    from agent_runtime.drivers import pydantic_ai

    before = len(fake.main_requests())
    fake.script(Reply(fault="error", status=400, error_type="invalid_request_error",
                      error_message="This model's maximum context length is 262144 tokens."),
                Reply(text="Done."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    assert 262_144 in pydantic_ai.CONTEXT_CAPS.values()
    assert [_sent_max_tokens(r) for r in fake.main_requests()[before:]] == [131_072, 32_768]
    assert replies(events, local_chat)[-1] == "Done."


# -- runtime scenarios on the in-process driver -----------------------------------------


async def test_s04_s05_long_run_code_detaches_and_its_finish_wakes_the_chat(client, db_session, local_chat, events,
                                                                            fake, monkeypatch):
    from agent_runtime import ledger

    monkeypatch.setattr(ledger, "DETACH_AFTER_SECONDS", 1.0)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=4)})]),
                Reply(text="It's running in the background."),
                Reply(text="The background step finished."))
    await send(client, local_chat, "run the long step")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed"
    job = [j for j in await jobs(db_session, local_chat) if j.tool_name == "run_code"][0]
    assert job.state == "detached" and job.bg_id, (job.state, job.bg_id)
    assert "in the background as task bg-" in json.dumps(fake.main_requests()[-1].body["messages"][-1])
    # The finish arrives as a notification and wakes the idle chat for one more turn.
    await events.wait(lambda: "The background step finished." in replies(events, local_chat), 30)
    assert len(events.of("agent_started", local_chat)) == 2
    assert "slept 4" in fake.main_requests()[-1].raw
    from agent.v2.working_state import recall

    async with db_session() as session:
        records = await recall(session, local_chat, job.bg_id, limit=10, offset=0)
        assert records[0]["id"] == job.id and records[0]["task_id"] == job.bg_id
        output = await recall(session, local_chat, job.id, limit=10, offset=0)
        assert "slept 4" in output and "still running" not in output


async def test_work_that_ends_while_the_agent_is_busy_is_told_at_its_next_step(client, db_session, local_chat, events,
                                                                               fake, monkeypatch):
    """Its report comes with the next tool result, and does not open another turn about finished work."""
    from agent_runtime import ledger

    monkeypatch.setattr(ledger, "DETACH_AFTER_SECONDS", 1.0)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=2), "background": True})]),
                Reply(tool_calls=[ToolCall("run_code", {"code": "import asyncio\nawait asyncio.sleep(0.9)\nprint('looked')"})]),
                Reply(tool_calls=[ToolCall("run_code", {"code": "import asyncio\nawait asyncio.sleep(0.9)\nprint('looked')"})]),
                Reply(tool_calls=[ToolCall("run_code", {"code": "import asyncio\nawait asyncio.sleep(0.9)\nprint('looked')"})]),
                Reply(text="All of it is done."),
                Reply(text="A turn nobody needed."))
    await send(client, local_chat, "start it and go on")
    await turn_ends(events, local_chat)
    sent = fake.main_requests()[-1].raw
    assert "task-notification" in sent and "slept 2" in sent
    await asyncio.sleep(1.5)
    assert len(events.of("agent_started", local_chat)) == 1
    assert replies(events, local_chat)[-1] == "All of it is done."


async def test_s06_timer_fires_after_a_restart(client, db_session, local_chat, events, fake):
    from datetime import datetime, timedelta

    from agent.v2 import timers
    from agent_runtime.actor import actors
    from database import AgentTimer

    note = new_canary("timer")
    async with db_session() as session:
        await timers.create_timer(session, local_chat, minutes=5, note=f"check the render {note}", repeat=False)
    # The backend "restarts": no actor for the chat; the timer row is all there is.
    actors._actors.pop(("default", local_chat), None)
    async with db_session() as session:
        row = (await session.execute(select(AgentTimer).where(AgentTimer.chat_id == local_chat))).scalar_one()
        row.fire_at = datetime.utcnow() - timedelta(seconds=1)
        await session.commit()
    fake.script(Reply(text="Checked the render."))
    assert await timers.fire_due_timers("default") == 1
    await events.wait(lambda: "Checked the render." in replies(events, local_chat), 30)
    assert note in fake.main_requests()[-1].raw


async def test_s14_a_lost_session_rebuilds_from_items_with_media_and_replays_nothing(client, db_session, local_chat,
                                                                                    events, fake):
    from PIL import Image

    from agent.v2.workspace import get_workspace_dir
    from agent_runtime.actor import actors

    workspace = Path(get_workspace_dir(local_chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 40), (20, 160, 40)).save(workspace / "green.png")
    fake.script(Reply(tool_calls=[ToolCall("view_image", {"path": "green.png"})]), Reply(text="Green."))
    await send(client, local_chat, "look at green.png")
    await turn_ends(events, local_chat)
    actor = actors.existing("default", local_chat)
    await actor.close()
    actors._actors.pop(("default", local_chat), None)

    fake.script(Reply(text="Still green."))
    await send(client, local_chat, "what color was it?")
    await turn_ends(events, local_chat, 2)
    messages = fake.main_requests()[-1].body["messages"]
    assert any(isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
               for m in messages if m["role"] == "tool"), "the earlier image is in the rebuilt history"
    assert len([j for j in await jobs(db_session, local_chat) if j.tool_name == "view_image"]) == 1


async def test_s16_switching_provider_mid_chat_keeps_the_conversation(client, db_session, providers, events, fake):
    from agent_runtime.actor import actors
    from database import Chat

    chat_id = await new_chat(db_session, providers["chat"].models[0].id)
    try:
        said = new_canary("before")
        fake.script(Reply(text="Noted on the local model."))
        await send(client, chat_id, f"remember {said}")
        await turn_ends(events, chat_id)
        assert fake.main_requests()[-1].api == "chat"
        async with db_session() as session:
            chat = await session.get(Chat, chat_id)
            chat.model_slug = providers["responses"].models[0].id
            await session.commit()
        fake.script(Reply(text="Noted on the key."))
        await send(client, chat_id, "and now?")
        await turn_ends(events, chat_id, 2)
        request = fake.main_requests()[-1]
        assert request.api == "responses" and said in request.raw
        assert replies(events, chat_id)[-1] == "Noted on the key."
    finally:
        await actors.forget("default", chat_id)


async def test_s23_a_local_only_chat_starts_no_harness_and_calls_only_the_local_server(
        client, db_session, local_chat, events, fake, monkeypatch):
    import httpx

    from ai_connections import claude_launch

    def no_harness(*args, **kwargs):
        raise AssertionError("a harness program was started for a local chat")

    monkeypatch.setattr(claude_launch, "client", no_harness)
    hosts = []
    original = httpx.AsyncClient.send

    async def record(self, request, *args, **kwargs):
        hosts.append(request.url.host)
        return await original(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*"})]), Reply(text="Local only."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    assert replies(events, local_chat) == ["Local only."]
    model_hosts = {h for h in hosts if h not in ("test", "testserver")}
    assert model_hosts == {"127.0.0.1"}, hosts


async def test_s24_lockdown_runs_hosted_choices_on_the_local_model(client, db_session, providers, events, fake,
                                                                   monkeypatch):
    from agent_runtime.actor import actors
    from privacy_lockdown import PRIMARY_ENV

    monkeypatch.setenv(PRIMARY_ENV, "1")
    for wire in ("responses", "chatgpt"):
        chat_id = await new_chat(db_session, providers[wire].models[0].id)
        try:
            before = len(fake.main_requests())
            fake.script(Reply(text="from the local model"))
            await send(client, chat_id, "hello")
            await turn_ends(events, chat_id)
            sent = fake.main_requests()[before:]
            assert sent and {r.api for r in sent} == {"chat"}, [r.api for r in sent]
            assert all(r.model == WIRES["chat"][1] for r in sent)
        finally:
            await actors.forget("default", chat_id)


async def test_s27_flow_chat_runs_with_flow_tools_and_a_broken_build_gets_one_nudge(client, db_session, providers,
                                                                                     events, fake):
    from agent_runtime.actor import actors
    from database import Chat

    flow = (await client.post("/api/flows", json={"name": "Runtime flow"})).json()
    async with db_session() as session:
        row = Chat(name="Flow chat", model_slug=providers["chat"].models[0].id, flow_id=flow["id"])
        session.add(row)
        await session.commit()
        chat_id = row.id
    try:
        fake.script(Reply(tool_calls=[ToolCall("write_file", {"file_path": "program.py",
                                                              "content": "def broken(:\n    pass\n"})]),
                    Reply(text="I'll fix it later."),
                    Reply(text="Fixed now."))
        await send(client, chat_id, "build the flow")
        await turn_ends(events, chat_id)
        first = [r for r in fake.main_requests() if "build the flow" in r.raw][0]
        offered = set(first.tool_names())
        assert "flow_update" in offered and "run_code" not in offered and "finish" in offered
        results = await items(db_session, chat_id, "tool_result")
        assert any("FAILED to build" in (r.tool_result or "") for r in results), [r.tool_result for r in results]
        assert replies(events, chat_id)[-1] == "Fixed now."
        assert "reported unresolved work" in fake.main_requests()[-1].raw
    finally:
        await actors.forget("default", chat_id)


async def test_s28_outside_start_runs_on_the_actor_and_survives_takeover(client, db_session, local_chat, events,
                                                                         fake):
    import threading

    from agent import run_agent
    from database import Chat, ChatItem
    from utils.websocket import ws_manager

    async with db_session() as session:
        session.add(ChatItem(chat_id=local_chat, item_type="user_message", message_text="outside brief"))
        await session.commit()
    fake.script(Reply(text="Brief done."))
    async with db_session() as session:
        chat = await session.get(Chat, local_chat)
        await asyncio.wait_for(run_agent(chat, "outside brief", session, ws_manager), 30)
    # The outside start waited for the actor's turn.
    assert replies(events, local_chat) == ["Brief done."]

    # Taken over from the desktop while the next outside turn runs: the waiter is
    # canceled, the turn carries on.
    hold = threading.Event()
    async with db_session() as session:
        session.add(ChatItem(chat_id=local_chat, item_type="user_message", message_text="second brief"))
        await session.commit()
    fake.script(Reply(text="Second done.", hold=hold))
    async with db_session() as session:
        chat = await session.get(Chat, local_chat)
        waiter = asyncio.create_task(run_agent(chat, "second brief", session, ws_manager))

        async def requested():
            return fake.pending() == 0
        await wait_until(requested, 30)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    hold.set()
    await events.wait(lambda: "Second done." in replies(events, local_chat), 30)


async def test_s35_unknown_generation_outcomes_pick_the_work_up_and_are_not_resubmitted(client, db_session, local_chat,
                                                                                          events, fake):
    from agent_runtime.actor import recover, settle_at_startup
    from database import RuntimeIntent

    # Submitted when the process died; the queue no longer has the job.
    async with db_session() as session:
        session.add(RuntimeIntent(chat_id=local_chat, intent_id="gen-lost-1", generation_job_id=4242,
                                  state="submitted"))
        await session.commit()
    fake.script(Reply(text="I'll look for it before running it again."))
    pending = await settle_at_startup()

    async def serving():
        return True
    await recover(serving=serving, pending=pending)
    await turn_ends(events, local_chat)
    request = fake.main_requests()[-1]
    assert "<restart>" in request.raw and "generation jobs 4242" in request.raw
    assert "run again only what's missing" in request.raw
    assert not await jobs(db_session, local_chat)
    # Told once: the notice is history from here on, not news on every turn.
    fake.script(Reply(text="Anything else?"))
    await send(client, local_chat, "ok")
    await turn_ends(events, local_chat, count=2)
    assert fake.main_requests()[-1].raw.count("generation jobs 4242") == 1


async def test_the_same_call_repeated_is_nudged_then_paused(client, db_session, local_chat, events, fake):
    same = ToolCall("glob", {"pattern": "*.nothing"})
    fake.script(*[Reply(tool_calls=[same]) for _ in range(15)], Reply(text="never asked"))
    await send(client, local_chat, "keep looking")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed"
    assert replies(events, local_chat)[-1].startswith("I've repeated the same step 15 times in a row")
    assert fake.pending() == 1, "the model was asked again after the pause"
    nudged = [r for r in fake.main_requests() if "same tool call with the same arguments 5 times" in r.raw]
    assert nudged, "the fifth repeat was nudged"
    assert len([j for j in await jobs(db_session, local_chat) if j.tool_name == "glob"]) == 15


async def test_different_calls_without_visible_progress_get_one_reminder_and_continue(
    client, local_chat, events, fake, monkeypatch,
):
    from agent_runtime.drivers import pydantic_ai as driver

    monkeypatch.setattr(driver, "QUIET_STEPS", 3)
    monkeypatch.setattr(driver, "QUIET_SECONDS", 0)
    before = len(fake.main_requests())
    fake.script(*[Reply(tool_calls=[ToolCall("glob", {"pattern": f"clip-{i}*"})]) for i in range(5)],
                Reply(text="Finished the cut."))
    await send(client, local_chat, "Find the clips")
    await turn_ends(events, local_chat)
    requests = fake.main_requests()[before:]
    assert len(requests) == 6 and "without a visible update" not in requests[2].raw
    assert "without a visible update" in requests[3].raw
    assert requests[-1].raw.count("without a visible update") == 1
    assert replies(events, local_chat)[-1] == "Finished the cut."


async def test_slow_single_step_and_a_new_steer_do_not_trigger_progress_reminders():
    from agent_runtime.drivers.pydantic_ai import QUIET_STEPS, _TurnTotals

    totals = _TurnTotals(steps=1, checkpoint_time=0)
    assert totals.progress_reminder() is None
    totals.steps = QUIET_STEPS
    totals.steered()
    assert totals.progress_reminder() is None


async def test_sdk_display_is_visible_progress_but_printed_words_are_not(client, local_chat, events, fake, monkeypatch):
    from agent_runtime.drivers import pydantic_ai as driver

    monkeypatch.setattr(driver, "QUIET_STEPS", 1)
    monkeypatch.setattr(driver, "QUIET_SECONDS", 0)
    _pictures(local_chat, ["candidate.png"])
    before = len(fake.main_requests())
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": "stimma.show('candidate.png', role='intermediate')"})]),
                Reply(tool_calls=[ToolCall("run_code", {"code": "print('items to user via stimma.show()')"})]),
                Reply(text="Done."))
    await send(client, local_chat, "Preview the first clip")
    await turn_ends(events, local_chat)
    requests = fake.main_requests()[before:]
    assert "without a visible update" not in requests[1].raw
    assert "without a visible update" in requests[2].raw


async def test_later_code_recovers_a_real_receipt_from_this_turn(client, db_session, local_chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"label": "Choosing clips", "code":
                    "stimma.state['trim'] = 1.25\nprint('candidate', 7 * 13)"})]),
                Reply(tool_calls=[ToolCall("run_code", {"label": "Cutting video", "code":
                    "runs = await stimma.recall('choosing')\n"
                    "print(await stimma.recall(runs[0]['id']), stimma.state['trim'])"})]),
                Reply(text="Done."))
    await send(client, local_chat, "Choose shots")
    await turn_ends(events, local_chat)
    results = await items(db_session, local_chat, "tool_result")
    assert results[-1].tool_result == "candidate 91 1.25"


async def test_turn_telemetry_is_reported(client, db_session, local_chat, events, fake, monkeypatch):
    import telemetry

    tracked = []

    class Client:
        def track(self, name, props, category=None):
            tracked.append((name, props))

    monkeypatch.setattr(telemetry, "get_telemetry_client", lambda: Client())
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*"})]), Reply(text="Done."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    turns = [p for n, p in tracked if n == "agent_turn_completed"]
    assert turns and turns[-1]["status"] == "completed" and turns[-1]["toolCallCount"] == 1
    assert turns[-1]["llmSource"] == "endpoint" and turns[-1]["agentContext"] == "main"


async def test_chatgpt_plan_limit_is_a_typed_card(client, db_session, providers, events, fake):
    from agent_runtime.actor import actors

    chat_id = await new_chat(db_session, providers["chatgpt"].models[0].id)
    try:
        fake.script(Reply(fault="error", status=429, error_type="subscription_sharing_usage_limit_exceeded",
                          error_message="Usage limit reached."))
        await send(client, chat_id, "hello")
        stopped = await turn_ends(events, chat_id)
        assert stopped[-1]["reason"] == "error"
        card = events.created(chat_id, "error")[-1]
        assert meta(card)["error_type"] == "chatgpt_rate_limited"
        assert card["message_text"] == "ChatGPT plan limit reached."
    finally:
        await actors.forget("default", chat_id)


# -- stopping from outside the turn ---------------------------------------------------


async def test_abort_before_an_edit_stops_the_turn_and_nothing_more_runs(client, db_session, local_chat, events, fake):
    from agent_runtime.actor import actors

    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=3)})]),
                Reply(text="after the old turn"))
    await send(client, local_chat, "run the slow step")
    await running_tool(db_session, local_chat, "run_code")
    requests_before = len(fake.main_requests())
    response = await client.post(f"/api/chats/{local_chat}/abort")
    assert response.status_code == 200, response.text
    # It returns only once the turn is over.
    assert not actors.existing("default", local_chat).running
    job = [j for j in await jobs(db_session, local_chat) if j.tool_name == "run_code"][-1]
    assert job.state == "cancelled" and job.decision == "kill"
    results_before = len(await items(db_session, local_chat, "tool_result"))
    await asyncio.sleep(4)  # past the step's own end
    assert len(fake.main_requests()) == requests_before, "the old turn asked the model again"
    assert len(await items(db_session, local_chat, "tool_result")) == results_before
    assert "after the old turn" not in replies(events, local_chat)
    # The edit that follows runs as a turn of its own.
    fake.clear_script()
    fake.script(Reply(text="fresh turn"))
    await send(client, local_chat, "edited message")
    await events.wait(lambda: "fresh turn" in replies(events, local_chat), 30)


async def test_abort_while_a_job_is_still_setting_up_settles_it_as_cancelled(client, db_session, local_chat,
                                                                              fake, monkeypatch):
    # The job row reads running before the tool itself starts. A kill in that gap must
    # still settle it, or the edit that follows sees a job that never ends.
    import agent_runtime.dispatch as dispatch

    real_enabled_skills = dispatch._enabled_skills
    in_setup = asyncio.Event()

    async def setup_until_killed(*args, **kwargs):
        # The turn reads the skills too; hold only the job's own setup.
        if not asyncio.current_task().get_name().startswith("runtime-job-"):
            return await real_enabled_skills(*args, **kwargs)
        in_setup.set()
        await asyncio.Event().wait()  # held here until the kill cancels it

    monkeypatch.setattr(dispatch, "_enabled_skills", setup_until_killed)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=3)})]),
                Reply(text="after the old turn"))
    await send(client, local_chat, "run the slow step")
    await asyncio.wait_for(in_setup.wait(), 60)
    response = await client.post(f"/api/chats/{local_chat}/abort")
    assert response.status_code == 200, response.text
    job = [j for j in await jobs(db_session, local_chat) if j.tool_name == "run_code"][-1]
    assert job.state == "cancelled" and job.decision == "kill"


async def test_an_outside_cancel_stops_the_turn_and_a_takeover_does_not(db_session, local_chat, events, fake,
                                                                         monkeypatch):
    import threading
    import uuid

    from database import ChatItem
    from mcp_server import jobs as mcp_jobs
    from mcp_server.access import Caller
    from mcp_server.models import McpOperation

    monkeypatch.setattr(mcp_jobs, "check_execution", lambda: None)
    monkeypatch.setattr(mcp_jobs.access, "resolve", lambda caller, ref, kind: ref)
    caller = Caller(profile_id="default", client_id="outside", database_id="db", stamp="stamp")

    async def start(brief: str) -> str:
        job_id = uuid.uuid4().hex
        async with db_session() as session:
            session.add(ChatItem(chat_id=local_chat, item_type="user_message", message_text=brief))
            session.add(McpOperation(id=job_id, client_id="outside", operation="agent_start", request_key=job_id,
                                     input_hash="x", input_json=json.dumps({"brief": brief}), state="queued",
                                     chat_id=local_chat))
            await session.commit()
        mcp_jobs.spawn(caller, job_id)
        return job_id

    async def state(job_id: str) -> str:
        async with db_session() as session:
            return (await session.get(McpOperation, job_id)).state

    # The desktop takes the chat over: the job ends, the turn carries on.
    hold = threading.Event()
    fake.script(Reply(text="Kept going.", hold=hold))
    first = await start("outside brief")

    async def requested():
        return fake.pending() == 0
    await wait_until(requested, 30)
    await mcp_jobs.takeover("default", local_chat)
    await asyncio.sleep(0.2)
    hold.set()
    await events.wait(lambda: "Kept going." in replies(events, local_chat), 30)
    assert await state(first) == "control_changed"

    # The outside caller cancels its job: the turn stops, and nothing more is asked of the model.
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=3)})]),
                Reply(text="never sent"))
    second = await start("second brief")
    await running_tool(db_session, local_chat, "run_code")
    requests_before = len(fake.main_requests())
    await mcp_jobs.cancel(caller, second)
    task = mcp_jobs._tasks.get(("default", second))
    if task is not None:
        await asyncio.wait_for(task, 30)
    await asyncio.sleep(4)
    assert len(fake.main_requests()) == requests_before, "the turn went on after its outside job was canceled"
    assert "never sent" not in replies(events, local_chat)
    job = [j for j in await jobs(db_session, local_chat) if j.tool_name == "run_code"][-1]
    assert job.state == "cancelled"
    assert await state(second) == "cancelled"


# -- what the model is sent ------------------------------------------------------------


async def test_valid_calls_keep_the_providers_own_state(client, db_session, providers, local_chat, events, fake):
    from agent_runtime.actor import actors

    # Gemini through its OpenAI-compatible endpoint: each call carries a thought signature.
    signature = {"google": {"thought_signature": "sig-abc123"}}
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*"}, extra_content=signature)]),
                Reply(text="Listed."))
    await send(client, local_chat, "list files")
    await turn_ends(events, local_chat)
    assistant = [m for m in fake.main_requests()[-1].body["messages"] if m.get("tool_calls")][-1]
    assert assistant["tool_calls"][0].get("extra_content") == signature, assistant

    # Anthropic: the thinking block (and its signature) goes back with the call.
    chat_id = await new_chat(db_session, providers["anthropic"].models[0].id)
    try:
        fake.script(Reply(thinking="plan the listing", tool_calls=[ToolCall("glob", {"pattern": "*"})]),
                    Reply(text="Listed again."))
        await send(client, chat_id, "list files")
        await turn_ends(events, chat_id)
        sent = fake.main_requests()[-1]
        assert sent.api == "anthropic", sent.api
        blocks = [b for m in sent.body["messages"] if m["role"] == "assistant" for b in m["content"]]
        assert {"type": "thinking", "thinking": "plan the listing", "signature": "fake-signature"} in blocks, blocks
        # And in the next turn, rebuilt from the chat's items.
        fake.script(Reply(text="ok"))
        await send(client, chat_id, "thanks")
        await turn_ends(events, chat_id, 2)
        blocks = [b for m in fake.main_requests()[-1].body["messages"] if m["role"] == "assistant"
                  for b in (m["content"] if isinstance(m["content"], list) else [])]
        assert any(b.get("type") == "thinking" and b.get("signature") == "fake-signature" for b in blocks), blocks
    finally:
        await actors.forget("default", chat_id)


async def test_the_next_turn_sees_a_reply_that_finished_after_its_message_was_saved(client, db_session, local_chat,
                                                                                      events, fake):
    import threading

    hold = threading.Event()
    first_reply, second = new_canary("first-reply"), new_canary("second")
    fake.script(Reply(text=f"First answer {first_reply}.", hold=hold), Reply(text="Second answer."))
    await send(client, local_chat, "first question")

    async def held():
        return fake.pending() == 1
    await wait_until(held, 30)
    await send(client, local_chat, f"second question {second}")  # saved while the first turn still runs
    hold.set()
    await turn_ends(events, local_chat, 2)
    messages = fake.main_requests()[-1].body["messages"]
    text = json.dumps(messages)
    assert first_reply in text, "the first turn's reply is missing from the next turn's history"
    assert second in messages[-1]["content"] and text.count(second) == 1
    assert text.index(first_reply) < text.index(second)


async def test_reused_call_ids_keep_each_batch_and_all_its_results(client, db_session, local_chat, events, fake):
    from agent.v2.workspace import get_workspace_dir

    workspace = Path(get_workspace_dir(local_chat, None))
    workspace.mkdir(parents=True, exist_ok=True)
    for name in ("alpha.a", "beta.b", "gamma.c", "delta.d"):
        (workspace / name).write_text(name)
    # A local server numbers calls from zero in every reply.
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*.a"}, id="call_0"),
                                  ToolCall("glob", {"pattern": "*.b"}, id="call_1")]),
                Reply(text="first batch done"))
    await send(client, local_chat, "look for a and b")
    await turn_ends(events, local_chat)
    fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*.c"}, id="call_0"),
                                  ToolCall("glob", {"pattern": "*.d"}, id="call_1")]),
                Reply(text="second batch done"))
    await send(client, local_chat, "now c and d")
    await turn_ends(events, local_chat, 2)
    fake.script(Reply(text="ok"))
    await send(client, local_chat, "thanks")
    await turn_ends(events, local_chat, 3)
    messages = fake.main_requests()[-1].body["messages"]
    results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    for name in ("alpha.a", "beta.b", "gamma.c", "delta.d"):
        assert any(name in str(r) for r in results.values()), (name, results)
    assert not any("interrupted" in str(r).lower() for r in results.values()), results
    # Every call is answered right after the reply that made it.
    for index, message in enumerate(messages):
        if message["role"] == "assistant" and message.get("tool_calls"):
            ids = [c["id"] for c in message["tool_calls"]]
            following = [m.get("tool_call_id") for m in messages[index + 1:index + 1 + len(ids)]]
            assert sorted(following) == sorted(ids), (ids, following)


async def test_a_loaded_skill_is_in_the_very_next_request(client, db_session, local_chat, events, fake, monkeypatch):
    from types import SimpleNamespace

    from agent.v2.tools import skill as skill_tool

    body = new_canary("skill-body")

    class Everywhere:
        def __getattr__(self, name):
            return True

    loaded = SimpleNamespace(skill=SimpleNamespace(qualified_name="test/brand", display_name="Brand",
                                                   environments=Everywhere()),
                             injection_text=lambda: f"## Skill: Brand\n{body}")
    monkeypatch.setattr(skill_tool, "load_skill", lambda name: loaded)
    monkeypatch.setattr(skill_tool, "ensure_skill_resources", lambda workspace: None)
    fake.script(Reply(tool_calls=[ToolCall("skill", {"action": "invoke", "name": "brand"})]),
                Reply(text="Using the brand skill."))
    await send(client, local_chat, "use the brand skill")
    await turn_ends(events, local_chat)
    messages = fake.main_requests()[-1].body["messages"]
    injected = [m for m in messages if body in json.dumps(m)]
    assert len(injected) == 1 and injected[0]["role"] == "user", injected
    position = messages.index(injected[0])
    assert messages[position - 1]["role"] == "tool", "the skill follows the call's result"
    assert len(await items(db_session, local_chat, "stimpack_injection")) == 1


# -- approvals -------------------------------------------------------------------------


async def test_a_card_saved_by_the_earlier_loop_runs_exactly_the_approved_call(client, db_session, local_chat, events,
                                                                                 fake):
    from agent.hitl import HumanActionRequest
    from database import Chat, ChatItem

    command = "uname -s && echo legacy-approved"
    async with db_session() as session:
        chat = await session.get(Chat, local_chat)
        settings = json.loads(chat.generation_settings or "{}")
        settings["_v2_pending"] = {
            "tool_name": "bash", "tool_call_id": "call_legacy_1",
            "fn_arguments": json.dumps({"command": command, "purpose": "check"}),
            "remaining_tool_calls": [{"fn_name": "write_file", "tool_call_id": "call_legacy_2",
                                      "fn_arguments": json.dumps({"file_path": "later.txt", "content": "x"})}],
            "turn": 1, "llm_provider_state": None,
        }
        chat.generation_settings = json.dumps(settings)
        card = HumanActionRequest(type="v2_tool_permission", prompt="Run a shell command?", node_id="call_legacy_1",
                                  tool_call_id="call_legacy_1",
                                  v2_tool_args={"command": command, "_v2_tool_name": "bash"}).to_dict()
        session.add(ChatItem(chat_id=local_chat, item_type="user_message", message_text="check the shell"))
        session.add(ChatItem(chat_id=local_chat, item_type="hitl_request", item_metadata=json.dumps(card)))
        await session.commit()
        request_id = (await items(db_session, local_chat, "hitl_request"))[-1].id
    fake.script(Reply(text="The shell works."))
    response = await client.post(f"/api/chats/{local_chat}/human-response",
                                 json={"approved": True, "scope": "once", "request_item_id": request_id})
    assert response.status_code == 200, response.text
    await events.wait(lambda: "The shell works." in replies(events, local_chat), 60)
    ran = [j for j in await jobs(db_session, local_chat) if j.tool_name == "bash"]
    assert len(ran) == 1 and ran[0].state == "done" and json.loads(ran[0].args_json)["command"] == command
    calls = [c for c in await items(db_session, local_chat, "tool_call") if c.tool_call_id == "call_legacy_1"]
    assert len(calls) == 1
    sent = fake.main_requests()[-1].raw
    assert "legacy-approved" in sent and "later.txt" in sent
    assert "Issue the call again" not in sent
    async with db_session() as session:
        chat = await session.get(Chat, local_chat)
        assert "_v2_pending" not in json.loads(chat.generation_settings or "{}")
    assert not (Path(get_workspace(local_chat)) / "later.txt").exists()


@pytest.mark.parametrize("card", ["approval", "question"])
async def test_an_outside_answer_to_an_earlier_loops_card_waits_for_the_turn(db_session, local_chat, events, fake,
                                                                              card):
    """The outside job runner answers with wait=True and reads the turn's outcome right after."""
    from agent.hitl import HumanActionRequest
    from database import Chat, ChatItem
    from routes.chats import HITLResponseRequest, apply_human_response

    reply = f"Turn after the {card}."
    async with db_session() as session:
        chat = await session.get(Chat, local_chat)
        settings = json.loads(chat.generation_settings or "{}")
        if card == "approval":
            settings["_v2_pending"] = {
                "tool_name": "bash", "tool_call_id": "call_outside_1",
                "fn_arguments": json.dumps({"command": "echo outside-approved", "purpose": "check"}),
                "remaining_tool_calls": [], "turn": 1, "llm_provider_state": None,
            }
            request = HumanActionRequest(type="v2_tool_permission", prompt="Run a shell command?",
                                         node_id="call_outside_1", tool_call_id="call_outside_1",
                                         v2_tool_args={"command": "echo outside-approved", "_v2_tool_name": "bash"})
            answer = HITLResponseRequest(approved=True, scope="once")
        else:
            settings["_v2_ask_pending"] = {"tool_call_id": "call_outside_2"}
            request = HumanActionRequest(type="ask_user", prompt="Square or wide?", node_id="call_outside_2",
                                         tool_call_id="call_outside_2")
            answer = HITLResponseRequest(answer="square")
        chat.generation_settings = json.dumps(settings)
        session.add(ChatItem(chat_id=local_chat, item_type="hitl_request", item_metadata=json.dumps(request.to_dict())))
        await session.commit()
    answer.request_item_id = (await items(db_session, local_chat, "hitl_request"))[-1].id
    fake.script(Reply(text=reply))
    async with db_session() as session:
        await asyncio.wait_for(apply_human_response(local_chat, answer, session, wait=True), 60)
    assert reply in [i.message_text for i in await items(db_session, local_chat, "assistant_message")], \
        "returned before the turn the answer started was over"


def get_workspace(chat_id):
    from agent.v2.workspace import get_workspace_dir
    return get_workspace_dir(chat_id, None)


async def test_approving_a_step_inside_a_delegated_task_resumes_that_task(client, db_session, local_chat, events,
                                                                         fake):
    command = "uname -s && echo delegated-run"
    fake.script(
        Reply(tool_calls=[ToolCall("delegate", {"task": "check the shell for me"})]),  # the chat's turn
        Reply(tool_calls=[ToolCall("bash", {"command": command, "purpose": "check"})]),  # inside the task
        Reply(text="Task report: delegated-run seen."),  # the task, after its approved step
        Reply(text="All done."),  # the chat's next turn
    )
    before = len(fake.main_requests())
    await send(client, local_chat, "delegate a shell check")
    await events.wait(lambda: bool(events.created(local_chat, "hitl_request")), 60)
    await asyncio.sleep(1)
    assert fake.pending() == 2, "the chat kept going while the card was up"
    request = events.created(local_chat, "hitl_request")[-1]
    response = await client.post(f"/api/chats/{local_chat}/human-response",
                                 json={"approved": True, "scope": "once", "request_item_id": request["id"]})
    assert response.status_code == 200, response.text
    await events.wait(lambda: "All done." in replies(events, local_chat), 90)
    assert fake.pending() == 0
    # The task carried on from the approved step: four requests in all (the task wasn't
    # started over), and the step's output reached the task once.
    assert len(fake.main_requests()) - before == 4
    assert len([r for r in fake.main_requests()[before:] if any(
        "delegated-run" in str(t.get("text")) and "Task report" not in str(t.get("text"))
        for t in r.tool_results())]) == 1
    delegate_call = [c for c in await items(db_session, local_chat, "tool_call") if c.tool_name == "delegate"][-1]
    results = [r for r in await items(db_session, local_chat, "tool_result")
               if r.tool_call_id == delegate_call.tool_call_id]
    assert results and "Task report" in results[-1].tool_result
    assert "Task report" in fake.main_requests()[-1].raw


# -- the watchdog ------------------------------------------------------------------------


async def test_s33_a_model_that_goes_silent_ends_the_turn_and_its_message_is_retried(
        client, db_session, local_chat, events, fake, monkeypatch):
    from agent_runtime import actor as actor_module
    from database import RuntimeInput

    monkeypatch.setattr(actor_module, "SILENT_TURN_SECONDS", 1.0)
    monkeypatch.setattr(actor_module, "WATCH_SECONDS", 0.2)
    monkeypatch.setattr(actor_module, "RETRY_BACKOFF_SECONDS", (1.5,))
    question = new_canary("silent")
    fake.script(Reply(text="Too late.", delay=6), Reply(text="Answered on the retry."))
    stops = len(events.of("agent_stopped", local_chat))
    await send(client, local_chat, question)
    stopped = await turn_ends(events, local_chat, stops + 1, timeout=15)
    assert stopped[-1]["reason"] == "error"
    errors_shown = [meta(i) for i in events.created(local_chat, "error")]
    assert [e["error_type"] for e in errors_shown] == ["harness_stalled"]
    async with db_session() as session:
        row = (await session.execute(select(RuntimeInput).where(RuntimeInput.chat_id == local_chat)
                                     .order_by(RuntimeInput.id.desc()).limit(1))).scalar_one()
        assert row.state == "held"  # kept for the retry, never left "running"
    await events.wait(lambda: "Answered on the retry." in replies(events, local_chat), 30)
    assert "Too late." not in replies(events, local_chat)
    assert len(fake.find(question)) == 2, "sent once, then once more on the retry"
    assert len(events.created(local_chat, "error")) == 1


async def test_a_running_call_keeps_a_quiet_turn_alive(client, db_session, local_chat, events, fake, monkeypatch):
    from agent_runtime import actor as actor_module

    monkeypatch.setattr(actor_module, "SILENT_TURN_SECONDS", 1.0)
    monkeypatch.setattr(actor_module, "WATCH_SECONDS", 0.2)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=3)})]),
                Reply(text="Slept well."))
    await send(client, local_chat, "sleep for a bit")
    await events.wait(lambda: "Slept well." in replies(events, local_chat), 30)
    assert not events.created(local_chat, "error")


# -- the Stop/steer race --------------------------------------------------------------


async def test_stop_before_a_steers_request_goes_out_leaves_it_for_the_next_turn(client, db_session, local_chat, events,
                                                                                 fake, monkeypatch):
    from agent_runtime.drivers.pydantic_ai import PydanticSession
    from database import RuntimeInput

    steer = new_canary("steer")
    original = PydanticSession._prefix_messages
    calls = {"n": 0}
    entered = asyncio.Event()

    async def slow_prefix(self):
        calls["n"] += 1
        if calls["n"] == 2:  # the request after the tool: the one carrying the steer
            entered.set()
            await asyncio.sleep(5)
        return await original(self)

    monkeypatch.setattr(PydanticSession, "_prefix_messages", slow_prefix)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=1)})]),
                Reply(text="never sent"))
    await send(client, local_chat, "run the step")
    await running_tool(db_session, local_chat, "run_code")
    response = await client.post(f"/api/chats/{local_chat}/steer", json={"steer_id": "race-1", "message_text": steer})
    assert response.status_code == 200
    await asyncio.wait_for(entered.wait(), 30)
    await client.post(f"/api/chats/{local_chat}/stop", json={})
    # Everything the stopped turn did is announced before its agent_stopped.
    stopped_at = next(i for i, (e, d) in enumerate(events.items)
                      if e == "agent_stopped" and d.get("chat_id") == local_chat and d.get("reason") == "cancelled")
    shown = [d for e, d in events.items[:stopped_at] if e == "chat_item_created" and d.get("chat_id") == local_chat
             and steer in (d["item"].get("message_text") or "")]
    assert not shown, "the stopped turn took the steer in"
    async with db_session() as session:
        row = (await session.execute(select(RuntimeInput).where(
            RuntimeInput.chat_id == local_chat, RuntimeInput.input_uid == "race-1"))).scalar_one()
        assert row.generation != 1 or row.state != "consumed", "consumed by the stopped turn"
    # It still reaches the model.
    monkeypatch.setattr(PydanticSession, "_prefix_messages", original)
    fake.clear_script()
    fake.script(Reply(text="Got both."), Reply(text="Got both."))
    await send(client, local_chat, "carry on")
    await events.wait(lambda: "Got both." in replies(events, local_chat), 30)
    assert fake.find(steer)
    from agent_runtime import chats as runtime_chats
    await asyncio.wait_for(runtime_chats.wait_idle(local_chat), 30)


# -- parity with Stimma's own loop -------------------------------------------------------


async def test_a_call_id_refused_before_a_restart_gets_a_fresh_run(client, db_session, providers, events, fake):
    from agent_runtime.actor import actors
    from agent_runtime.ledger import Ledger, Receipt

    chat_id = await new_chat(db_session, providers["chat"].models[0].id)
    try:
        async with db_session() as session:
            row = Ledger.new_row(chat_id, 1, "call_0", "glob", {"pattern": "*"}, state="refused")
            row.receipt = Receipt.text("Not run: the user stopped this turn.", is_error=True).to_json()
            session.add(row)
            await session.commit()
        fake.script(Reply(tool_calls=[ToolCall("glob", {"pattern": "*"}, id="call_0")]), Reply(text="Listed."))
        await send(client, chat_id, "list files")
        await turn_ends(events, chat_id)
        sent = fake.main_requests()[-1].tool_results()
        assert sent and "Not run" not in sent[-1]["text"], sent
        assert [j.state for j in await jobs(db_session, chat_id)] == ["refused", "done"]
    finally:
        await actors.forget("default", chat_id)


async def test_finish_ends_the_turn_after_the_calls_before_it(client, db_session, local_chat, events, fake):
    fake.script(Reply(text="Here you go.", tool_calls=[ToolCall("glob", {"pattern": "*"}), ToolCall("finish"),
                                                       ToolCall("write_file", {"file_path": "after.txt",
                                                                               "content": "x"})]),
                Reply(text="never asked"))
    before = len(fake.main_requests())
    await send(client, local_chat, "list and stop")
    stopped = await turn_ends(events, local_chat)
    assert stopped[-1]["reason"] == "completed"
    assert len(fake.main_requests()) == before + 1, "the model was asked again after finish"
    names = [c.tool_name for c in await items(db_session, local_chat, "tool_call")]
    assert names == ["glob"], names
    assert replies(events, local_chat) == ["Here you go."]


async def test_a_bare_finish_with_nothing_shown_is_asked_for_a_message(client, db_session, local_chat, events, fake):
    fake.script(Reply(tool_calls=[ToolCall("finish")]), Reply(text="All set."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    assert replies(events, local_chat) == ["All set."]
    assert "You called `finish`" in fake.main_requests()[-1].raw
    assert not await items(db_session, local_chat, "tool_call")


async def test_a_long_run_sheds_old_tool_output_before_dropping_steps(client, db_session, providers, events, fake):
    from agent.v2.workspace import get_workspace_dir
    from agent_runtime.actor import actors

    entry = providers["chat"]
    chat_id = await new_chat(db_session, entry.models[0].id)
    window = entry.models[0].max_context_tokens
    entry.models[0].max_context_tokens = 48_000
    try:
        workspace = Path(get_workspace_dir(chat_id, None))
        workspace.mkdir(parents=True, exist_ok=True)
        # Each result is small next to the window, but together they outgrow it.
        steps = 24
        for i in range(steps):
            (workspace / f"part{i}.txt").write_text("\n".join(f"part {i} line {n} " + "x" * 60 for n in range(50)))
        fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": "print('first shortlist ' * 230)"})]),
                    *[Reply(tool_calls=[ToolCall("read_file", {"file_path": f"part{i}.txt"})]) for i in range(steps)],
                    Reply(text="Read them all."))
        await send(client, chat_id, "read every part")
        await turn_ends(events, chat_id, timeout=120)
        raw = fake.main_requests()[-1].raw
        assert "[read_file result:" in raw, "old tool output wasn't compressed"
        original = next(j for j in await jobs(db_session, chat_id) if j.tool_name == "run_code")
        assert f"await stimma.recall({original.id})" in raw
        assert "were removed to fit the context window" not in raw, "whole steps were dropped first"
        assert f"part {steps - 1} line 0" in raw, "the newest result was compressed"
        assert replies(events, chat_id)[-1] == "Read them all."
    finally:
        entry.models[0].max_context_tokens = window
        await actors.forget("default", chat_id)


async def test_persisted_queue_drains_and_restart_interrupts_without_losing_queue(
    client, db_session, local_chat, events, fake
):
    first = new_canary("restart-msg")
    queued_next = new_canary("queued-next")
    fake.script(
        Reply(tool_calls=[ToolCall("run_code", {"code": SLOW_CODE.format(seconds=30)})]),
        Reply(text="Restarted cleanly."),
        Reply(text="Queued followup done."),
    )
    await send(client, local_chat, "run something slow")
    await running_tool(db_session, local_chat, "run_code")

    q = await client.post(
        f"/api/chats/{local_chat}/queue",
        json={"mode": "queue", "message_text": queued_next},
    )
    assert q.status_code == 200 and q.json()["status"] == "queued"

    r = await client.post(
        f"/api/chats/{local_chat}/restart",
        json={"message_text": first},
    )
    assert r.status_code == 200, r.text
    assert r.json()["interrupted"] is True

    # 3 agent_stopped events: 1 cancelled (original) + 1 completed (restart) + 1 completed (queued followup).
    stopped = await turn_ends(events, local_chat, count=3, timeout=45)
    assert [s["reason"] for s in stopped] == ["cancelled", "completed", "completed"]

    assert (await client.get(f"/api/chats/{local_chat}/queue")).json()["items"] == []
    assert replies(events, local_chat) == ["Restarted cleanly.", "Queued followup done."]
    assert len(fake.find(first)) >= 1
    assert len(fake.find(queued_next)) == 1
    users = await items(db_session, local_chat, "user_message")
    assert any(json.loads(u.item_metadata or "{}").get("stop_event") for u in users)
    assert sum(1 for u in users if first in (u.message_text or "")) == 1
    assert sum(1 for u in users if queued_next in (u.message_text or "")) == 1


async def test_leaving_turns_out_to_fit_the_window_shows_one_divider(client, db_session, providers, events, fake):
    from agent_runtime.actor import actors

    entry = providers["chat"]
    chat_id = await new_chat(db_session, entry.models[0].id)
    window = entry.models[0].max_context_tokens
    entry.models[0].max_context_tokens = 48_000
    try:
        # Eight turns of ~6k tokens each outgrow the window: the middle turns are left out.
        turns = 8
        fake.script(*[Reply(text=f"noted {i}") for i in range(turns)])
        for i in range(turns):
            await send(client, chat_id, f"note {i}: " + "word " * 4_800)
            await turn_ends(events, chat_id, count=i + 1, timeout=60)
        assert "were condensed" in fake.main_requests()[-1].raw, "no turns were left out"
        dividers = await items(db_session, chat_id, "context_compaction")
        assert [json.loads(d.item_metadata)["compaction"] for d in dividers] == [{"state": "trimmed"}]
    finally:
        entry.models[0].max_context_tokens = window
        await actors.forget("default", chat_id)
