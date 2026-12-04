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
    fake_server.clear_script()
    yield fake_server
    fake_server.clear_script()


def provider_entry(wire: str, base_url: str):
    from config import LLMProviderConfig, LLMProviderModelConfig

    kind, model_id = WIRES[wire]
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
    entries = [provider_entry(w, fake_server.openai_base_url) for w in WIRES]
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
    expected = {f["function"]["name"] for f in get_tools_schema("agent")} - {"finish"}
    assert set(request.tool_names()) == expected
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


async def test_parallel_calls_run_together(client, db_session, local_chat, events, fake):
    code = SLOW_CODE.format(seconds=2)
    fake.script(Reply(tool_calls=[ToolCall("run_code", {"code": code}), ToolCall("run_code", {"code": code})]),
                Reply(text="both done"))
    loop = asyncio.get_running_loop()
    started = loop.time()
    await send(client, local_chat, "two at once")
    await turn_ends(events, local_chat)
    assert loop.time() - started < 7, "the two calls ran one after the other"
    results = await items(db_session, local_chat, "tool_result")
    assert sum("slept 2" in (r.tool_result or "") for r in results) == 2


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


async def test_ask_user_ends_the_turn_and_the_answer_starts_the_next(client, db_session, local_chat, events, fake):
    from agent_runtime.actor import actors

    fake.script(Reply(tool_calls=[ToolCall("ask_user", {"question": "Square or wide?"})]), Reply(text="never asked"))
    await send(client, local_chat, "make a banner")
    await events.wait(lambda: bool(events.created(local_chat, "hitl_request")))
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
    # Calls in one reply run together: the sibling was admitted before the pause
    # (it ran and its result is kept) or refused after it; never run twice.
    written = [j for j in await jobs(db_session, local_chat) if j.tool_name == "write_file"]
    assert len(written) == 1 and written[0].state in ("done", "detached", "refused"), [(j.state) for j in written]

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
    fake.script(Reply(fault="error", status=400, error_type="invalid_request_error",
                      error_message="This model's maximum context length is 8192 tokens."))
    await send(client, local_chat, "hello")
    await turn_ends(events, local_chat)
    card = events.created(local_chat, "error")[-1]
    assert meta(card)["error_type"] == "context_overflow"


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
        assert "flow_update" in offered and "run_code" not in offered and "finish" not in offered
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


async def test_s35_unknown_generation_outcomes_reach_the_model_and_are_not_resubmitted(client, db_session, local_chat,
                                                                                       events, fake):
    from database import RuntimeIntent

    async with db_session() as session:
        session.add(RuntimeIntent(chat_id=local_chat, intent_id="gen-lost-1", generation_job_id=4242,
                                  state="outcome_unknown"))
        await session.commit()
    fake.script(Reply(text="I'll ask before retrying."))
    await send(client, local_chat, "did my render finish?")
    await turn_ends(events, local_chat)
    request = fake.main_requests()[-1]
    assert "generation jobs 4242" in request.raw and "ask before retrying" in request.raw
    assert not await jobs(db_session, local_chat)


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
