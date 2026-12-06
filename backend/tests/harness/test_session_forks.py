"""Session forks: deferred chat branches and parallel ephemeral subagent turns across every driver.

Covers:
- Unit decision matrix for ``forks.decide_pending`` and ``forks.prepare_branch_fork``
  (head, mid-chat anchored/unanchored, busy source, binding/driver/history/store mismatch,
  and chained branch off an untouched branch).
- Chat routes ``POST /api/chats/{id}/branch`` (with and without ``from_chatitem_id``)
  and ``POST /api/chats/{id}/fork`` delegation, including ``reasoning_effort``,
  ``original_chatitem_id``, dead ``project_id`` clearing, and scoped chat rejection.
- In-process (``pydantic_ai``): chat branch, parallel ephemeral ``run_forked_turn`` with
  snapshot isolation, sticky ``session_id`` affinity, zero parent DB writes, ephemeral
  caller tools, and S5 mid-turn LLM config pinning.
- Antigravity (``fake_acp_agent``): persistent head branch via ``session/fork``,
  mid-chat / unsupported / failed fork fallback to portable seeding, deletion cleanup
  isolated to forked conversation, and parallel ephemeral ``run_forked_turn`` with
  ephemeral caller tools and automatic fork-only cleanup.
- Claude Code (real ``claude`` binary + ``FakeModelServer``, skips if absent):
  cross-cwd persistent head & mid-chat anchored branch via ``materialize_claude_fork``,
  deletion removes only forked JSONL, parallel ephemeral ``run_forked_turn`` (zero-tool
  and caller-tool forks, zero leftover JSONL files), and busy-parent seeded fallback.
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
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from agent_runtime import forks, hosts, plan_pacing, scoped, seeding, sessions
from agent_runtime.drivers.acp import DRIVER as ACP_DRIVER, Store
from agent_runtime.testing.fake_acp_agent import write_launcher
from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools
from claude_probe import FAKE_API_KEY, claude_cli

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

needs_claude = pytest.mark.skipif(
    claude_cli() is None,
    reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)",
)

LOCAL_PROVIDER = "forks-local-test"
LOCAL_SLUG = f"{LOCAL_PROVIDER}:fake-local"
LOCAL_ALT_SLUG = f"{LOCAL_PROVIDER}:fake-alt"
CLAUDE_PROVIDER = "forks-claude-test"
CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_SLUG = f"{CLAUDE_PROVIDER}:{CLAUDE_MODEL}"
AGY_PROVIDER = "forks-agy-test"
AGY_MODEL = "gemini-4-neon"
AGY_SLUG = f"{AGY_PROVIDER}:{AGY_MODEL}"
ACCOUNT = "someone@example.com"
FORK_TAG = "FORK-PROMPT"


def q(name: str) -> str:
    return f"mcp__stimma__{name}"


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.items.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int | None = None) -> list[dict]:
        return [d for e, d in self.items if e == event and (chat_id is None or d.get("chat_id") == chat_id)]

    async def wait(self, predicate, timeout: float = 60.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


class FakeAgy:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.program = write_launcher(root / "bin")
        self.script_path = root / "script.json"
        self.log_path = root / "log.jsonl"
        self.home = root / "home"
        self.home.mkdir(exist_ok=True)
        self.own = root / "stimma-folder"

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


def _is_main_request(req) -> bool:
    if req.api != "anthropic":
        return True
    return has_tools(req) or FORK_TAG in req.raw


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            monkeypatch.delenv(key, raising=False)
    plan_pacing.reset()


@pytest.fixture(autouse=True)
def no_chat_titles(monkeypatch):
    import routes.chats as chats_route

    async def skip(*args, **kwargs):
        return None

    monkeypatch.setattr(chats_route, "auto_name_chat", skip)


@pytest.fixture(scope="module")
async def endpoint_port(test_app):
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
    with FakeModelServer(main_filter=_is_main_request, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture
def fake(fake_server):
    fake_server.clear_script()
    yield fake_server
    fake_server.clear_script()


@pytest.fixture(scope="module")
def claude_sandbox():
    root = Path(tempfile.mkdtemp(prefix="claude-forks-"))
    (root / "home").mkdir()
    (root / "config").mkdir()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module")
def agy_sandbox():
    root = Path(tempfile.mkdtemp(prefix="agy-forks-"))
    yield FakeAgy(root)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def agy_folder(agy_sandbox, monkeypatch):
    from agent_runtime.drivers import acp

    monkeypatch.setattr(acp, "chats_home", lambda: agy_sandbox.own)


@pytest.fixture(scope="module")
def providers_setup(test_app, fake_server, claude_sandbox, agy_sandbox):
    from ai_connections import picker
    from ai_connections.antigravity import provider as agy
    from ai_connections.base import Model
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Account, Located
    from config import LLMProviderConfig, LLMProviderModelConfig, get_settings

    settings = get_settings()
    local_entry = LLMProviderConfig(
        id=LOCAL_PROVIDER, kind="local", name="Fake Local",
        base_url=fake_server.openai_base_url, api_key="sk-fake-local-key",
        models=[
            LLMProviderModelConfig(id=LOCAL_SLUG, model_id="fake-local", name="Fake Local",
                                   max_context_tokens=32000, content_policy_enabled=False, input_modalities=["text"]),
            LLMProviderModelConfig(id=LOCAL_ALT_SLUG, model_id="fake-alt", name="Fake Alt",
                                   max_context_tokens=32000, content_policy_enabled=False, input_modalities=["text"]),
        ],
    )
    agy_model = picker.model_config(
        ACP_DRIVER, AGY_PROVIDER, Model(id=AGY_MODEL, name="Gemini 4 Neon", series="neon",
                                        efforts=["low", "medium", "high"]),
    )
    agy_entry = LLMProviderConfig(
        id=AGY_PROVIDER, kind=ACP_DRIVER, name="Antigravity", base_url="plan://antigravity",
        models=[agy_model],
        env={
            "FAKE_ACP_SCRIPT": str(agy_sandbox.script_path),
            "FAKE_ACP_LOG": str(agy_sandbox.log_path),
            "HOME": str(agy_sandbox.home),
        },
    )
    entries = [local_entry, agy_entry]
    orig_claude_locate = claude.locate
    if claude_cli() is not None:
        claude_model = picker.model_config(
            "claude", CLAUDE_PROVIDER,
            Model(id=CLAUDE_MODEL, name="Opus 5.5", series="opus", efforts=["low", "medium", "high"]),
        )
        claude_entry = LLMProviderConfig(
            id=CLAUDE_PROVIDER, kind="claude", name="Claude", base_url="plan://claude",
            models=[claude_model],
            env={
                "ANTHROPIC_BASE_URL": fake_server.base_url,
                "ANTHROPIC_API_KEY": FAKE_API_KEY,
                "HOME": str(claude_sandbox / "home"),
                "CLAUDE_CONFIG_DIR": str(claude_sandbox / "config"),
            },
        )
        entries.append(claude_entry)

        async def claude_locate():
            return Located(path=Path(claude_cli()), source="own")

        claude.locate = claude_locate

    ids = {e.id for e in entries}
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids] + entries

    orig_agy_locate = agy.locate

    async def agy_locate():
        return Located(path=agy_sandbox.program, source="own", version="1.5.24")

    agy.locate = agy_locate
    agy._status_cache = (time.monotonic(), (str(agy_sandbox.program), "1.5.24", False),
                         Account(signed_in=True, account=ACCOUNT))
    yield
    claude.locate = orig_claude_locate
    agy.locate = orig_agy_locate
    agy.forget_account()
    settings.llm_providers = [p for p in settings.llm_providers if p.id not in ids]


@pytest_asyncio.fixture
async def runtime(client, endpoint_port, providers_setup, agy_sandbox, monkeypatch):
    from agent_runtime.actor import actors
    from utils.websocket import ws_manager

    agy_sandbox.script()
    events = Events()
    monkeypatch.setattr(ws_manager, "broadcast", events.broadcast)
    yield SimpleNamespace(client=client, events=events, agy=agy_sandbox)
    await actors.shutdown()
    scoped.reset()


async def _db():
    from database_registry import get_database_registry
    return get_database_registry().get_database("default")


async def _create_chat(client, name: str, model_slug: str, **extra) -> int:
    from database import Chat

    db = await _db()
    async with db.async_session_maker() as session:
        row = Chat(name=name, model_slug=model_slug, **extra)
        session.add(row)
        await session.commit()
        return row.id


async def _send_and_wait(runtime, chat_id: int, text: str) -> None:
    before = len(runtime.events.of("agent_stopped", chat_id))
    resp = await runtime.client.post(
        f"/api/chats/{chat_id}/items",
        json={"item_type": "user_message", "message_text": text},
    )
    assert resp.status_code == 200, resp.text
    await runtime.events.wait(lambda: len(runtime.events.of("agent_stopped", chat_id)) > before)
    last = runtime.events.of("agent_stopped", chat_id)[-1]
    assert last.get("reason") == "completed", last


# -- 1. Unit tests for decide_pending & prepare_branch_fork ----------------------------------


async def test_decide_pending_matrix(monkeypatch):
    from agent_runtime.actor import actors

    src_head = forks.ForkSource(
        source_chat_id=10, source_session_id="sess-parent", source_binding="bind-1",
        source_cwd="/tmp/chat10", at_head=True, source_revision="rev-1",
        source_store=json.loads(Store(home="/tmp/agy", owned=True).to_json()),
    )
    row = SimpleNamespace(
        driver="claude", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_head.to_json(),
    )

    # Head eligible (unanchored Claude with unchanged source)
    d = forks.decide_pending(
        row, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    )
    assert d.mode == "native_fork" and d.source_session_id == "sess-parent" and d.up_to_message_id is None

    # Unanchored Claude head falls back when source chat advanced
    assert forks.decide_pending(
        row, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-2",
    ).reason == "source_changed"

    # Anchored Claude head stays native_fork pinned to the captured UUID even after source advances
    src_head_anchored = forks.ForkSource(
        source_chat_id=10, source_session_id="sess-parent", source_binding="bind-1",
        source_cwd="/tmp/chat10", at_head=True, source_revision="rev-1", up_to_message_id="uuid-head",
    )
    row_head_anchored = SimpleNamespace(
        driver="claude", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_head_anchored.to_json(),
    )
    d_pinned = forks.decide_pending(
        row_head_anchored, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-2",
    )
    assert d_pinned.mode == "native_fork" and d_pinned.up_to_message_id == "uuid-head"

    # Driver mismatch
    assert forks.decide_pending(
        row, driver="antigravity", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "driver_changed"
    # Binding mismatch
    assert forks.decide_pending(
        row, driver="claude", bind="bind-2", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "binding_changed"
    # History edited before first turn
    assert forks.decide_pending(
        row, driver="claude", bind="bind-1", revision="rev-edited", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "history_changed"

    # Mid-chat anchored Claude -> native_fork with up_to_message_id
    src_mid = forks.ForkSource(
        source_chat_id=10, source_session_id="sess-parent", source_binding="bind-1",
        source_cwd="/tmp/chat10", at_head=False, source_revision="rev-1", up_to_message_id="msg-uuid-1",
    )
    row_mid = SimpleNamespace(
        driver="claude", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_mid.to_json(),
    )
    d_mid = forks.decide_pending(
        row_mid, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-2",
    )
    assert d_mid.mode == "native_fork" and d_mid.up_to_message_id == "msg-uuid-1"

    # Mid-chat unanchored Claude -> portable_context
    src_unanchored = forks.ForkSource(
        source_chat_id=10, source_session_id="sess-parent", source_binding="bind-1",
        source_cwd="/tmp/chat10", at_head=False, source_revision="rev-1", up_to_message_id=None,
    )
    row_unanchored = SimpleNamespace(
        driver="claude", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_unanchored.to_json(),
    )
    assert forks.decide_pending(
        row_unanchored, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "no_mid_chat_anchor"

    # ACP head vs source advanced vs mid-chat vs store changed
    row_acp_head = SimpleNamespace(
        driver="antigravity", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_head.to_json(),
    )
    assert forks.decide_pending(
        row_acp_head, driver="antigravity", bind="bind-1", revision="rev-1",
        profile_id="default", store=Store(home="/tmp/agy", owned=True),
        source_current_revision="rev-1",
    ).mode == "native_fork"
    assert forks.decide_pending(
        row_acp_head, driver="antigravity", bind="bind-1", revision="rev-1",
        profile_id="default", store=Store(home="/tmp/agy", owned=True),
        source_current_revision="rev-2",
    ).reason == "source_changed"
    assert forks.decide_pending(
        row_acp_head, driver="antigravity", bind="bind-1", revision="rev-1",
        profile_id="default", store=Store(home="/tmp/other", owned=True),
        source_current_revision="rev-1",
    ).reason == "store_changed"
    row_acp_mid = SimpleNamespace(
        driver="antigravity", binding="bind-1", transcript_revision="rev-1",
        state="pending_fork", fork_source=src_mid.to_json(),
    )
    assert forks.decide_pending(
        row_acp_mid, driver="antigravity", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "acp_mid_chat_unsupported"

    # Source busy -> portable_context
    monkeypatch.setattr(actors, "existing", lambda p, c: SimpleNamespace(running=True) if c == 10 else None)
    assert forks.decide_pending(
        row, driver="claude", bind="bind-1", revision="rev-1", profile_id="default",
        source_current_revision="rev-1",
    ).reason == "source_busy"


async def test_branch_and_fork_routes_and_chained_pending_fork(runtime):
    from database import Chat, ChatItem, RuntimeSession

    db = await _db()
    chat_id = await _create_chat(runtime.client, "Origin Chat", CLAUDE_SLUG, reasoning_effort="high")

    async with db.async_session_maker() as session:
        u1 = ChatItem(chat_id=chat_id, item_type="user_message", message_text="first")
        a1 = ChatItem(chat_id=chat_id, item_type="assistant_message", message_text="reply one",
                      item_metadata=json.dumps({"driver_anchor": {"session": "sess-A", "assistant_uuid": "uuid-1"}}))
        u2 = ChatItem(chat_id=chat_id, item_type="user_message", message_text="second")
        a2 = ChatItem(chat_id=chat_id, item_type="assistant_message", message_text="reply two",
                      item_metadata=json.dumps({"driver_anchor": {"session": "sess-A", "assistant_uuid": "uuid-2"}}))
        session.add_all([u1, a1, u2, a2])
        await session.flush()
        rev = seeding.revision([u1, a1, u2, a2])
        session.add(RuntimeSession(
            chat_id=chat_id, driver="claude", model=CLAUDE_MODEL, binding="bind-A",
            vendor_session_id="sess-A", persist=True, transcript_revision=rev, state="active",
        ))
        await session.commit()
        a1_id, a2_id = a1.id, a2.id

    # 1. Head branch (no from_chatitem_id) via /branch
    r_head = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r_head.status_code == 200, r_head.text
    head_chat = r_head.json()
    assert head_chat["reasoning_effort"] == "high"
    assert head_chat["original_chatitem_id"] == a2_id

    # 2. Chained branch off untouched branch via /fork (no from_chatitem_id)
    r_chain = await runtime.client.post(f"/api/chats/{head_chat['id']}/fork")
    assert r_chain.status_code == 200, r_chain.text
    chain_chat = r_chain.json()

    # 3. Mid-chat branch via /fork?from_chatitem_id=a1_id
    r_mid = await runtime.client.post(f"/api/chats/{chat_id}/fork?from_chatitem_id={a1_id}")
    assert r_mid.status_code == 200, r_mid.text
    mid_chat = r_mid.json()

    async with db.async_session_maker() as session:
        p_head = await forks.pending(session, head_chat["id"], driver="claude")
        p_chain = await forks.pending(session, chain_chat["id"], driver="claude")
        p_mid = await forks.pending(session, mid_chat["id"], driver="claude")
        assert p_head is not None
        assert p_chain is not None
        assert p_mid is not None
        s_head = forks.ForkSource.from_json(p_head.fork_source)
        s_chain = forks.ForkSource.from_json(p_chain.fork_source)
        s_mid = forks.ForkSource.from_json(p_mid.fork_source)
        assert s_head and s_head.at_head and s_head.source_session_id == "sess-A"
        assert s_chain and s_chain.at_head and s_chain.source_session_id == "sess-A"
        assert s_mid and not s_mid.at_head and s_mid.up_to_message_id == "uuid-1"

        # 4. Scoped chat refused (409)
        sc = Chat(name="", scope_kind="tool_screen", scope_key="tab-refuse")
        session.add(sc)
        await session.commit()
        sc_id = sc.id

    r_scoped = await runtime.client.post(f"/api/chats/{sc_id}/branch")
    assert r_scoped.status_code == 409


# -- 2. In-process (pydantic_ai) branch, parallel ephemeral forks, and S5 config pinning -----


async def test_pydantic_parallel_ephemeral_forks_and_branch(runtime, fake):
    from database import ChatItem

    chat_id = await _create_chat(runtime.client, "Pydantic Parent", LOCAL_SLUG)
    fake.script(Reply(text="Parent remembers SECRET-ALPHA-42."))
    await _send_and_wait(runtime, chat_id, "Remember SECRET-ALPHA-42.")

    # Plant an older large tool_result well past STALE_TURN_THRESHOLD so _compress_stale_items
    # would mutate the parent row in-place if ephemeral forks didn't skip persistent compression.
    db = await _db()
    large_result = json.dumps({"tool_name": "read_file", "result": "X" * 6000})
    async with db.async_session_maker() as session:
        session.add_all([
            ChatItem(chat_id=chat_id, item_type="tool_call", tool_name="read_file",
                     tool_call_id="stale-call-1", tool_args='{"path":"notes.txt"}'),
            ChatItem(chat_id=chat_id, item_type="tool_result", tool_call_id="stale-call-1",
                     tool_result=large_result),
            *[item for idx in range(5) for item in (
                ChatItem(chat_id=chat_id, item_type="user_message", message_text=f"follow-up {idx}"),
                ChatItem(chat_id=chat_id, item_type="assistant_message", message_text=f"ack {idx}"),
            )],
        ])
        await session.commit()
        before_rows = [
            (r.id, r.item_type, r.message_text, r.tool_args, r.tool_result)
            for r in (await session.execute(
                select(ChatItem).where(ChatItem.chat_id == chat_id).order_by(ChatItem.id)
            )).scalars().all()
        ]

    seen_args: list[dict] = []

    async def score_handler(args: dict) -> str:
        seen_args.append(args)
        return json.dumps({"ok": True, "tag": args.get("tag")})

    score_tool = hosts.CallerTool(
        name="record_variant",
        description="Record a variant",
        parameters={"type": "object", "properties": {"tag": {"type": "string"}}, "required": ["tag"]},
        handler=score_handler,
    )

    def answer_fork(req):
        body = json.loads(req.raw)
        has_variant_result = any(
            m.get("role") == "tool" and "v-tool" in json.dumps(m)
            for m in body.get("messages", [])
        )
        if req.tool_names() and not has_variant_result:
            return Reply(tool_calls=[ToolCall("record_variant", {"tag": "v-tool"})])
        if "VARIANT-A" in req.raw:
            return Reply(text="Fork A done")
        if "VARIANT-B" in req.raw:
            return Reply(text="Fork B done")
        return Reply(text="Fork Tool done")

    fake.script(answer_fork, answer_fork, answer_fork, answer_fork)
    before_reqs = len(fake.requests)

    res_a, res_b, res_tool = await asyncio.gather(
        scoped.run_forked_turn("default", chat_id, "Write VARIANT-A"),
        scoped.run_forked_turn("default", chat_id, "Write VARIANT-B"),
        scoped.run_forked_turn("default", chat_id, "Use tool", caller_tools=[score_tool]),
    )

    assert res_a.outcome == "completed" and res_a.forked is True and res_a.text == "Fork A done"
    assert res_b.outcome == "completed" and res_b.forked is True and res_b.text == "Fork B done"
    assert res_tool.outcome == "completed" and res_tool.forked is True and res_tool.text == "Fork Tool done"
    assert len(res_tool.tool_calls) == 1 and res_tool.tool_calls[0].name == "record_variant"
    assert seen_args == [{"tag": "v-tool"}]

    # Every fork saw parent history, kept sticky session_id, and zero-tool forks sent no tools.
    fork_reqs = fake.requests[before_reqs:]
    assert len(fork_reqs) == 4
    for req in fork_reqs:
        assert "SECRET-ALPHA-42" in req.raw
        assert req.headers.get("x-stimma-session") == f"chat-{chat_id}"
    zero_tool_reqs = [r for r in fork_reqs if "VARIANT-A" in r.raw or "VARIANT-B" in r.raw]
    assert len(zero_tool_reqs) == 2
    for req in zero_tool_reqs:
        assert not req.tool_names()

    # Zero mutations (including no stale-item compression) to parent ChatItem rows!
    async with db.async_session_maker() as session:
        after_rows = [
            (r.id, r.item_type, r.message_text, r.tool_args, r.tool_result)
            for r in (await session.execute(
                select(ChatItem).where(ChatItem.chat_id == chat_id).order_by(ChatItem.id)
            )).scalars().all()
        ]
    assert after_rows == before_rows


async def test_ephemeral_fork_plan_holds_errors_and_grant_isolation(runtime, fake, monkeypatch):
    """Regressions for S3 (error_during_execution), S4 (ChatGPT plan holds), S5 (revoke_chat), S6 (cancel cleanup)."""
    from agent_runtime.drivers import base as ev
    from agent_runtime.drivers.pydantic_ai import PydanticSession
    from agent_runtime.mcp.grants import grants
    from agent_runtime.small_calls import PlanCallError
    import llm
    import llm_resolver
    from llm_resolver import LLMUnavailableError

    # S3: Claude error_during_execution with rejected rate limit must fail and hold plan_pacing.
    class _RateLimitedSession:
        async def events(self):
            yield ev.RateLimit(status="rejected", resets_at=int(time.time()) + 120, kind="five_hour", utilization=1.0)
            yield ev.TurnEnded(
                session_id="s-1", subtype="error_during_execution", is_error=True,
                result="rate limit reached", taken_in=[], usage=None, model_usage=None,
                api_error_status=429, terminal_reason=None, duration_ms=10,
            )

    _, turn_err = await forks._consume_ephemeral(_RateLimitedSession(), timeout=5.0, driver_kind="claude")
    assert turn_err is not None and turn_err.error_type == "plan_limit"
    with pytest.raises(PlanCallError):
        plan_pacing.check("claude")
    plan_pacing.reset()

    # S4: ChatGPT-plan ephemeral forks note rate limits and fail fast on subsequent forks.
    chat_id = await _create_chat(runtime.client, "ChatGPT Hold Parent", LOCAL_SLUG)
    real_get_cfg = llm_resolver.get_chat_llm_config
    llm_calls = 0

    async def chatgpt_cfg(model_slug, role="agent", effort=None):
        cfg = await real_get_cfg(model_slug, role=role, effort=effort)
        return cfg.model_copy(update={"provider_kind": "chatgpt"})

    async def failing_llm(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        err = LLMUnavailableError("ChatGPT limit hit", code="chatgpt_rate_limited", status_code=429)
        err.chatgpt_plan_error = ("chatgpt_rate_limited", "ChatGPT limit hit")
        raise err

    monkeypatch.setattr(llm_resolver, "get_chat_llm_config", chatgpt_cfg)
    real_llm_completion = llm.llm_completion
    monkeypatch.setattr(llm, "llm_completion", failing_llm)

    with pytest.raises(scoped.TurnFailed):
        await scoped.run_forked_turn("default", chat_id, "first chatgpt fork")
    assert llm_calls == 1
    with pytest.raises(scoped.TurnFailed):
        await scoped.run_forked_turn("default", chat_id, "second chatgpt fork held")
    assert llm_calls == 1  # held by plan_pacing.check("chatgpt"), never hit llm_completion
    plan_pacing.reset()
    monkeypatch.setattr(llm_resolver, "get_chat_llm_config", real_get_cfg)
    monkeypatch.setattr(llm, "llm_completion", real_llm_completion)

    # S4b: ChatGPT credential refresh 429 records a hold and prevents a second fork from refreshing.
    import chatgpt_auth
    from config import LLMProviderConfig, LLMProviderModelConfig, get_settings

    settings = get_settings()
    orig_providers = list(settings.llm_providers)
    chatgpt_slug = "chatgpt-test-plan:gpt-5.3"
    settings.llm_providers = [
        *orig_providers,
        LLMProviderConfig(
            id="chatgpt-test-plan",
            name="ChatGPT Test",
            kind="chatgpt",
            base_url=chatgpt_auth.API_BASE_URL,
            models=[LLMProviderModelConfig(id=chatgpt_slug, model_id="gpt-5.3", name="GPT-5.3")],
        ),
    ]
    refresh_calls = 0

    async def failing_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        raise chatgpt_auth.ChatGPTAuthError("Refresh rate limited", code="chatgpt_rate_limited", retry_after=120)

    orig_get_access_token = chatgpt_auth.get_access_token
    monkeypatch.setattr(chatgpt_auth, "get_access_token", failing_refresh)
    try:
        cgpt_chat_id = await _create_chat(runtime.client, "ChatGPT Refresh Hold", chatgpt_slug)
        with pytest.raises(scoped.TurnFailed):
            await scoped.run_forked_turn("default", cgpt_chat_id, "first refresh fork")
        assert refresh_calls == 1
        with pytest.raises(scoped.TurnFailed):
            await scoped.run_forked_turn("default", cgpt_chat_id, "second refresh fork held")
        assert refresh_calls == 1  # held before credential resolution/refresh

        # S4c: A route whose requested slug is 'local' (no ChatGPT provider_id on Route)
        # that resolves to ChatGPT inside llm_resolver still honors the hold before refresh.
        plan_pacing.reset()
        refresh_calls = 0
        real_inner = llm_resolver._get_chat_llm_config_inner

        async def local_resolves_to_chatgpt(model_slug, role="agent", effort=None):
            if model_slug == "local":
                return await real_inner(chatgpt_slug, role=role, effort=effort)
            return await real_inner(model_slug, role=role, effort=effort)

        monkeypatch.setattr(llm_resolver, "_get_chat_llm_config_inner", local_resolves_to_chatgpt)
        local_fallback_chat = await _create_chat(runtime.client, "Local Fallback ChatGPT", "local")
        with pytest.raises(scoped.TurnFailed):
            await scoped.run_forked_turn("default", local_fallback_chat, "first fallback refresh")
        assert refresh_calls == 1
        with pytest.raises(scoped.TurnFailed):
            await scoped.run_forked_turn("default", local_fallback_chat, "second fallback held")
        assert refresh_calls == 1
        monkeypatch.setattr(llm_resolver, "_get_chat_llm_config_inner", real_inner)

        # S4d + S4e: Two concurrent forks serialized on _refresh_lock only attempt _refresh once,
        # and hitting the active 5s hold never extends/resets its deadline to 60s.
        plan_pacing.reset()
        monkeypatch.setattr(chatgpt_auth, "get_access_token", orig_get_access_token)
        monkeypatch.setattr(chatgpt_auth, "_access_token", None)
        monkeypatch.setattr(chatgpt_auth, "_access_expires_at", 0.0)
        fake_account = SimpleNamespace(scopes=[chatgpt_auth.PLAN_SCOPE])
        monkeypatch.setattr(chatgpt_auth, "load_account", lambda: fake_account)
        inner_refresh_calls = 0
        in_refresh = asyncio.Event()
        release_refresh = asyncio.Event()

        async def slow_failing_refresh(_account):
            nonlocal inner_refresh_calls
            inner_refresh_calls += 1
            in_refresh.set()
            await release_refresh.wait()
            raise chatgpt_auth.ChatGPTAuthError("Short refresh 429", code="chatgpt_rate_limited", retry_after=5)

        monkeypatch.setattr(chatgpt_auth, "_refresh", slow_failing_refresh)
        t1 = asyncio.create_task(scoped.run_forked_turn("default", cgpt_chat_id, "concurrent 1"))
        await asyncio.wait_for(in_refresh.wait(), 5)
        t2 = asyncio.create_task(scoped.run_forked_turn("default", cgpt_chat_id, "concurrent 2"))
        await asyncio.sleep(0.05)  # let t2 pass outer check and queue on _refresh_lock
        release_refresh.set()
        results = await asyncio.gather(t1, t2, return_exceptions=True)
        assert all(isinstance(r, scoped.TurnFailed) for r in results)
        assert inner_refresh_calls == 1  # second fork rechecked hold inside _refresh_lock

        held_until_after_first = plan_pacing._plan("chatgpt").held_until
        assert held_until_after_first - time.monotonic() <= 6.0
        with pytest.raises(scoped.TurnFailed):
            await scoped.run_forked_turn("default", cgpt_chat_id, "third held fork")
        assert plan_pacing._plan("chatgpt").held_until == held_until_after_first

        # S4f: Real HTTP 401 through llm_http triggers forced refresh inside
        # ephemeral_plan_pacing; when OAuth refresh returns 429 (Retry-After: 5),
        # only one refresh runs, both forks report chatgpt_rate_limited (not
        # chatgpt_not_signed_in), and pacing keeps the 5-second hold.
        import httpx
        import llm_http

        plan_pacing.reset()
        monkeypatch.setattr(chatgpt_auth, "_access_token", "valid-initial-token")
        monkeypatch.setattr(chatgpt_auth, "_access_expires_at", time.time() + 3600.0)
        forced_refresh_calls = 0
        in_forced = asyncio.Event()
        release_forced = asyncio.Event()

        async def slow_forced_refresh(_account):
            nonlocal forced_refresh_calls
            forced_refresh_calls += 1
            in_forced.set()
            await release_forced.wait()
            raise chatgpt_auth.ChatGPTAuthError("Forced refresh 429", code="chatgpt_rate_limited", retry_after=5)

        orig_async_client = llm_http.httpx.AsyncClient
        transport_401 = httpx.MockTransport(
            lambda req: httpx.Response(401, json={"error": {"code": "invalid_api_key"}}, request=req)
        )

        class _Mock401AsyncClient(orig_async_client):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = transport_401
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(chatgpt_auth, "_refresh", slow_forced_refresh)
        monkeypatch.setattr(llm, "llm_completion", real_llm_completion)
        monkeypatch.setattr(llm_http.httpx, "AsyncClient", _Mock401AsyncClient)
        try:
            f1 = asyncio.create_task(scoped.run_forked_turn("default", cgpt_chat_id, "401 fork 1"))
            await asyncio.wait_for(in_forced.wait(), 5)
            f2 = asyncio.create_task(scoped.run_forked_turn("default", cgpt_chat_id, "401 fork 2"))
            await asyncio.sleep(0.05)
            release_forced.set()
            forced_results = await asyncio.gather(f1, f2, return_exceptions=True)
            assert all(isinstance(r, scoped.TurnFailed) for r in forced_results)
            assert all(r.result.error_code == "chatgpt_rate_limited" for r in forced_results)
            assert forced_refresh_calls == 1
            remaining_hold = plan_pacing._plan("chatgpt").held_until - time.monotonic()
            assert 0 < remaining_hold <= 6.0
        finally:
            monkeypatch.setattr(llm_http.httpx, "AsyncClient", orig_async_client)
    finally:
        plan_pacing.reset()
        settings.llm_providers = orig_providers

    # S5: revoke_chat (idle close/restart) preserves ephemeral fork grants, while chat deletion
    # revokes both token lookup and direct in-process dispatch for ephemeral caller tools.
    from agent_runtime import dispatch

    parent_tok, parent_grant = grants.issue_chat(
        profile_id="default", chat_id=chat_id, workspace_dir="/tmp", tool_scope="agent",
    )
    fork_tok, fork_grant = grants.issue_fork(
        profile_id="default", chat_id=chat_id, workspace_dir="/tmp", tool_scope="agent",
    )
    deleted_tool_calls = 0

    async def _deleted_tool_handler(_args: dict) -> str:
        nonlocal deleted_tool_calls
        deleted_tool_calls += 1
        return "should not run"

    hosts.attach_grant_tools(fork_grant.grant_id, [
        hosts.CallerTool(
            name="deleted_tool", description="test",
            parameters={"type": "object", "properties": {}},
            handler=_deleted_tool_handler,
        ),
    ])
    try:
        grants.revoke_chat("default", chat_id)
        assert not grants.is_live(parent_grant) and grants.lookup(parent_tok) is None
        assert grants.is_live(fork_grant) and grants.lookup(fork_tok) is not None
        del_resp = await runtime.client.delete(f"/api/chats/{chat_id}")
        assert del_resp.status_code == 200
        assert not grants.is_live(fork_grant) and grants.lookup(fork_tok) is None
        receipt = await dispatch.call(fork_grant, "call-after-delete", "deleted_tool", {})
        assert receipt.is_error is True
        assert deleted_tool_calls == 0
    finally:
        hosts.forget_grant(fork_grant.grant_id)

    # Create a fresh chat for S6 cancel-during-close test (since chat_id was deleted above).
    chat_id = await _create_chat(runtime.client, "Cancel Cleanup Parent", LOCAL_SLUG)

    # S6: Cancellation during session.close() still cleans up fork grant and caller tools.
    closing = asyncio.Event()
    release_close = asyncio.Event()
    orig_close = PydanticSession.close

    async def slow_close(self):
        closing.set()
        try:
            await release_close.wait()
        finally:
            await orig_close(self)

    monkeypatch.setattr(PydanticSession, "close", slow_close)
    fake.script(Reply(text="ok"))
    before_grants = {g.grant_id for g in grants.live_grants()}
    tool = hosts.CallerTool(
        name="noop_tool", description="noop", parameters={"type": "object", "properties": {}},
        handler=lambda a: asyncio.sleep(0, result="ok"),
    )
    task = asyncio.create_task(scoped.run_forked_turn("default", chat_id, "cancel during close", caller_tools=[tool]))
    await asyncio.wait_for(closing.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release_close.set()
    await asyncio.sleep(0)
    after_grants = {g.grant_id for g in grants.live_grants()}
    assert after_grants == before_grants
    assert not any(gid not in before_grants for gid in hosts._grant_callers)


async def test_pydantic_pins_llm_config_within_turn_s5(runtime, fake, monkeypatch):
    """S5: changing the resolved LLM config mid-turn keeps the pinned config for remaining steps."""
    import llm_resolver

    chat_id = await _create_chat(runtime.client, "S5 Pin Test", LOCAL_SLUG)
    call_count = 0
    real_get = llm_resolver.get_chat_llm_config

    async def switching_get(model_slug, role="agent", effort=None):
        nonlocal call_count
        call_count += 1
        chosen = LOCAL_SLUG if call_count == 1 else LOCAL_ALT_SLUG
        return await real_get(chosen, role=role, effort=effort)

    monkeypatch.setattr(llm_resolver, "get_chat_llm_config", switching_get)

    fake.script(
        Reply(tool_calls=[ToolCall("glob", {"pattern": "*.none"})]),
        Reply(text="finished with pinned model"),
    )
    before = len(fake.requests)
    await _send_and_wait(runtime, chat_id, "Check files")

    turn_reqs = fake.requests[before:]
    assert len(turn_reqs) >= 2
    models_sent = [json.loads(r.raw).get("model") for r in turn_reqs]
    assert all(m == "fake-local" for m in models_sent), models_sent
    assert call_count == 1  # resolved once per turn, pinned across tool loop steps


# -- 3. Antigravity (fake_acp_agent) persistent branch & parallel ephemeral forks ------------


async def test_acp_persistent_head_branch_and_delete_isolation(runtime):
    runtime.agy.script([
        [{"text": "Parent remembered BLUE-ORBIT."}],
        [{"text": "Branched reply from native fork."}],
    ])
    chat_id = await _create_chat(runtime.client, "Agy Origin", AGY_SLUG)
    await _send_and_wait(runtime, chat_id, "Remember BLUE-ORBIT.")

    db = await _db()
    async with db.async_session_maker() as session:
        parent_row = await sessions.current(session, chat_id, driver=ACP_DRIVER)
        assert parent_row is not None and parent_row.vendor_session_id
        parent_sid = parent_row.vendor_session_id

    # Branch at head
    r = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r.status_code == 200, r.text
    branch_id = r.json()["id"]

    await _send_and_wait(runtime, branch_id, "What color was the orbit?")

    fork_logs = runtime.agy.log("session/fork")
    assert len(fork_logs) == 1
    assert fork_logs[0]["source_session_id"] == parent_sid
    fork_sid = fork_logs[0]["forked_session_id"]
    assert fork_sid != parent_sid

    # No portable seed text was sent on the native fork turn
    prompts_sent = runtime.agy.log("prompt")
    assert len(prompts_sent) == 2
    assert "<conversation-so-far>" not in prompts_sent[1]["text"]

    async with db.async_session_maker() as session:
        branch_row = await sessions.current(session, branch_id, driver=ACP_DRIVER)
        assert branch_row is not None and branch_row.vendor_session_id == fork_sid
        assert await forks.pending(session, branch_id) is None

    # Deleting the branched chat cleans ONLY the forked session, leaving parent untouched
    del_resp = await runtime.client.delete(f"/api/chats/{branch_id}")
    assert del_resp.status_code == 200
    cleaned = await runtime.agy.wait("clean", count=1)
    assert cleaned[0]["ids"] == [fork_sid]
    assert parent_sid not in cleaned[0]["ids"]


async def test_acp_branch_fallbacks_mid_chat_and_unsupported(runtime, monkeypatch):
    from agent_runtime.drivers.acp import AcpSession
    from database import ChatItem

    runtime.agy.script([
        [{"text": "Turn 1"}],
        [{"text": "Turn 2"}],
        [{"text": "Stale-head seeded reply"}],
        [{"text": "Mid-chat seeded reply"}],
        [{"text": "Fallback after failed fork"}],
        [{"text": "Parent raced ahead"}],
        [{"text": "Branch recovered via seed"}],
    ])
    chat_id = await _create_chat(runtime.client, "Agy Fallback", AGY_SLUG)
    await _send_and_wait(runtime, chat_id, "First message")

    # Branch at head after Turn 1, then advance the parent before the branch runs (S2).
    r_stale = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r_stale.status_code == 200
    stale_head_branch_id = r_stale.json()["id"]

    await _send_and_wait(runtime, chat_id, "Second message")
    await _send_and_wait(runtime, stale_head_branch_id, "Continue from turn 1 head")
    assert runtime.agy.log("session/fork") == []
    prompts_stale = runtime.agy.log("prompt")
    assert "<conversation-so-far>" in prompts_stale[-1]["text"]
    assert "Second message" not in prompts_stale[-1]["text"]

    db = await _db()
    async with db.async_session_maker() as session:
        items = (await session.execute(
            select(ChatItem).where(ChatItem.chat_id == chat_id).order_by(ChatItem.id)
        )).scalars().all()
        first_assistant = next(i for i in items if i.item_type == "assistant_message")

    # Mid-chat branch on ACP -> falls back to session/new + portable seeding
    r = await runtime.client.post(f"/api/chats/{chat_id}/branch?from_chatitem_id={first_assistant.id}")
    assert r.status_code == 200
    mid_branch_id = r.json()["id"]
    await _send_and_wait(runtime, mid_branch_id, "Continue from turn 1")

    assert runtime.agy.log("session/fork") == []
    prompts_sent = runtime.agy.log("prompt")
    assert "<conversation-so-far>" in prompts_sent[-1]["text"]

    # Head branch when agy fails session/fork -> falls back cleanly to session/new + seed
    runtime.agy.script([[{"text": "Fallback after failed fork"}]], fail_fork=True)
    r2 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r2.status_code == 200
    head_branch_id = r2.json()["id"]
    await _send_and_wait(runtime, head_branch_id, "Try native fork")

    prompts_after = runtime.agy.log("prompt")
    assert "<conversation-so-far>" in prompts_after[-1]["text"]

    # S2 TOCTOU: branch passes pre-start source_revision check, pauses in AcpSession.start,
    # parent finishes another turn, branch resumes -> must discard the stale native fork and
    # seed from its copied history (without the post-branch parent turn).
    runtime.agy.script([
        [{"text": "Parent raced ahead"}],
        [{"text": "Branch recovered via seed"}],
    ], fail_fork=False)
    r3 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r3.status_code == 200
    race_branch_id = r3.json()["id"]

    paused_fork_start = asyncio.Event()
    release_fork_start = asyncio.Event()
    orig_start = AcpSession.start

    async def gated_start(self):
        if self.spec.fork and not paused_fork_start.is_set():
            paused_fork_start.set()
            await release_fork_start.wait()
        return await orig_start(self)

    monkeypatch.setattr(AcpSession, "start", gated_start)
    branch_task = asyncio.create_task(_send_and_wait(runtime, race_branch_id, "Branch raced turn"))
    await asyncio.wait_for(paused_fork_start.wait(), 10)
    await _send_and_wait(runtime, chat_id, "POST-BRANCH-RACE-SECRET")
    release_fork_start.set()
    await asyncio.wait_for(branch_task, 20)

    prompts_race = runtime.agy.log("prompt")
    assert "<conversation-so-far>" in prompts_race[-1]["text"]
    assert "POST-BRANCH-RACE-SECRET" not in prompts_race[-1]["text"]
    # Discarded forked ACP conversation was cleaned up.
    cleaned = await runtime.agy.wait("clean", count=1)
    assert len(cleaned) >= 1

    # S2 silent continuation: parent receives a prompt on ACP with no ChatItem change
    # while branch startup is paused -> prompt marker advances and branch falls back to seed.
    from agent_runtime.actor import actors
    from agent_runtime.drivers import base as ev

    runtime.agy.script([
        [{"text": ""}],  # silent continuation on parent (no visible reply)
        [{"text": "Branch seeded after silent parent prompt"}],
    ], fail_fork=False)
    r4 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r4.status_code == 200
    silent_branch_id = r4.json()["id"]

    paused_silent = asyncio.Event()
    release_silent = asyncio.Event()

    async def gated_start_silent(self):
        if self.spec.fork and not paused_silent.is_set():
            paused_silent.set()
            await release_silent.wait()
        return await orig_start(self)

    monkeypatch.setattr(AcpSession, "start", gated_start_silent)
    silent_task = asyncio.create_task(_send_and_wait(runtime, silent_branch_id, "Branch silent race"))
    await asyncio.wait_for(paused_silent.wait(), 10)
    parent_actor = actors.existing("default", chat_id)
    assert parent_actor is not None and isinstance(parent_actor.session, AcpSession)
    await parent_actor.session.send(ev.TurnInput(uid="silent-cont", text="Silent continuation", opens_turn=True))
    async for event in parent_actor.session.events():
        if isinstance(event, ev.TurnEnded):
            break
    release_silent.set()
    await asyncio.wait_for(silent_task, 20)
    monkeypatch.setattr(AcpSession, "start", orig_start)

    prompts_silent = runtime.agy.log("prompt")
    assert "<conversation-so-far>" in prompts_silent[-1]["text"]

    # S2 regression: stopping the branch while awaiting post-fork revalidation must close
    # the forked AcpSession cleanly and leave no live process behind.
    r5 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r5.status_code == 200
    cancel_branch_id = r5.json()["id"]

    started_harnesses: list[AcpSession] = []

    async def recording_start(self):
        res = await orig_start(self)
        if self.spec.fork:
            started_harnesses.append(self)
        return res

    reval_paused = asyncio.Event()
    reval_release = asyncio.Event()
    orig_curr_rev = forks.current_source_revision
    rev_calls = 0

    async def gated_rev(db_s, row):
        nonlocal rev_calls
        rev_calls += 1
        if rev_calls == 2:
            reval_paused.set()
            await reval_release.wait()
        return await orig_curr_rev(db_s, row)

    monkeypatch.setattr(AcpSession, "start", recording_start)
    monkeypatch.setattr(forks, "current_source_revision", gated_rev)
    try:
        r_send = await runtime.client.post(
            f"/api/chats/{cancel_branch_id}/items",
            json={"item_type": "user_message", "message_text": "Stop during reval"},
        )
        assert r_send.status_code == 200
        await asyncio.wait_for(reval_paused.wait(), 10)
        assert len(started_harnesses) == 1 and started_harnesses[0].alive
        unclaimed_sid = started_harnesses[0].session_id
        assert unclaimed_sid
        clean_before = len(runtime.agy.log("clean"))
        stop_resp = await runtime.client.post(f"/api/chats/{cancel_branch_id}/stop")
        assert stop_resp.status_code == 200
        # Wait briefly for the canceled attach coroutine to unwind, close the harness,
        # and remove the unclaimed forked conversation from disk.
        for _ in range(50):
            if not started_harnesses[0].alive:
                break
            await asyncio.sleep(0.05)
        assert not started_harnesses[0].alive
        cleaned_after = await runtime.agy.wait("clean", count=clean_before + 1)
        assert any(unclaimed_sid in entry["ids"] for entry in cleaned_after[clean_before:])
    finally:
        reval_release.set()
        monkeypatch.setattr(AcpSession, "start", orig_start)
        monkeypatch.setattr(forks, "current_source_revision", orig_curr_rev)

    # S2 epoch restart: after a simulated backend restart (new _PROCESS_EPOCH and reset
    # prompt counters), an ACP pending fork created before restart must fall back to
    # portable seeding even if the prompt sequence number matches.
    from agent_runtime.drivers import acp as acp_driver

    runtime.agy.script([[{"text": "Seeded after restart epoch change"}]], fail_fork=False)
    r6 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r6.status_code == 200
    restart_branch_id = r6.json()["id"]
    forks_before_restart = len(runtime.agy.log("session/fork"))
    orig_epoch = acp_driver._PROCESS_EPOCH
    monkeypatch.setattr(acp_driver, "_PROCESS_EPOCH", "restarted-epoch")
    try:
        await _send_and_wait(runtime, restart_branch_id, "After restart")
    finally:
        monkeypatch.setattr(acp_driver, "_PROCESS_EPOCH", orig_epoch)
    assert len(runtime.agy.log("session/fork")) == forks_before_restart
    assert "<conversation-so-far>" in runtime.agy.log("prompt")[-1]["text"]

    # S2 mid-RPC cancel: Stop arrives while _request_session('session/fork') is awaiting
    # the reply (after ACP wrote the fork to disk, before _open_session records session_id).
    r7 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r7.status_code == 200
    mid_rpc_branch_id = r7.json()["id"]

    orig_start_request = None
    from agent_runtime.drivers.acp import _Rpc

    orig_start_request = _Rpc.start_request
    fork_future_ready = asyncio.Event()
    release_fork_future = asyncio.Event()
    captured_fork_sid: list[str] = []

    def gated_start_request(self, method, params):
        rid, fut = orig_start_request(self, method, params)
        if method == "session/fork" and not fork_future_ready.is_set():
            wrapped = asyncio.get_running_loop().create_future()

            async def _delay_delivery():
                reply = await fut
                captured_fork_sid.append(str((reply or {}).get("sessionId") or ""))
                fork_future_ready.set()
                await release_fork_future.wait()
                if not wrapped.done():
                    wrapped.set_result(reply)

            asyncio.create_task(_delay_delivery())
            return rid, wrapped
        return rid, fut

    monkeypatch.setattr(_Rpc, "start_request", gated_start_request)
    clean_before_mid = len(runtime.agy.log("clean"))
    try:
        r_mid = await runtime.client.post(
            f"/api/chats/{mid_rpc_branch_id}/items",
            json={"item_type": "user_message", "message_text": "Stop mid session/fork"},
        )
        assert r_mid.status_code == 200
        await asyncio.wait_for(fork_future_ready.wait(), 10)
        assert captured_fork_sid and captured_fork_sid[0]
        stop_task_1 = asyncio.create_task(
            runtime.client.post(f"/api/chats/{mid_rpc_branch_id}/stop")
        )
        await asyncio.sleep(0.05)
        stop_task_2 = asyncio.create_task(
            runtime.client.post(f"/api/chats/{mid_rpc_branch_id}/stop")
        )
        await asyncio.sleep(0.05)
        release_fork_future.set()
        stop_1, stop_2 = await asyncio.gather(stop_task_1, stop_task_2)
        assert stop_1.status_code == 200 and stop_2.status_code == 200
        cleaned_mid = await runtime.agy.wait("clean", count=clean_before_mid + 1)
        assert any(captured_fork_sid[0] in entry["ids"] for entry in cleaned_mid[clean_before_mid:])
    finally:
        release_fork_future.set()
        monkeypatch.setattr(_Rpc, "start_request", orig_start_request)

    # S2 tool-attach failure cancel: Stop arrives while _cleanup_start() is closing ACP after
    # _tools_attached returns False; forget_session and grant revocation still complete.
    r8 = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r8.status_code == 200
    attach_fail_branch_id = r8.json()["id"]

    from agent_runtime.drivers import acp as acp_driver
    from agent_runtime.mcp.grants import grants

    orig_tools_attached = acp_driver._tools_attached
    orig_close = acp_driver.AcpSession.close
    orig_issue_chat = grants.issue_chat
    in_attach_close = asyncio.Event()
    release_attach_close = asyncio.Event()
    attach_fail_sid: list[str] = []
    attach_fail_tokens: list[str] = []

    async def fake_tools_not_attached(_endpoint, _grant_id):
        return False

    async def gated_close(self):
        if self.forked and self.session_id and not in_attach_close.is_set():
            attach_fail_sid.append(self.session_id)
            in_attach_close.set()
            await release_attach_close.wait()
        return await orig_close(self)

    def tracking_issue_chat(*args, **kwargs):
        tok, gr = orig_issue_chat(*args, **kwargs)
        if kwargs.get("chat_id") == attach_fail_branch_id:
            attach_fail_tokens.append(tok)
        return tok, gr

    monkeypatch.setattr(acp_driver, "_tools_attached", fake_tools_not_attached)
    monkeypatch.setattr(acp_driver.AcpSession, "close", gated_close)
    monkeypatch.setattr(grants, "issue_chat", tracking_issue_chat)
    clean_before_attach = len(runtime.agy.log("clean"))
    try:
        r_att = await runtime.client.post(
            f"/api/chats/{attach_fail_branch_id}/items",
            json={"item_type": "user_message", "message_text": "Stop during tool-attach cleanup"},
        )
        assert r_att.status_code == 200
        await asyncio.wait_for(in_attach_close.wait(), 10)
        assert attach_fail_sid and attach_fail_tokens
        stop_att_task = asyncio.create_task(
            runtime.client.post(f"/api/chats/{attach_fail_branch_id}/stop")
        )
        await asyncio.sleep(0.05)
        release_attach_close.set()
        stop_att = await stop_att_task
        assert stop_att.status_code == 200
        cleaned_att = await runtime.agy.wait("clean", count=clean_before_attach + 1)
        assert any(attach_fail_sid[0] in entry["ids"] for entry in cleaned_att[clean_before_attach:])
        assert grants.lookup(attach_fail_tokens[0]) is None
    finally:
        release_attach_close.set()
        monkeypatch.setattr(acp_driver, "_tools_attached", orig_tools_attached)
        monkeypatch.setattr(acp_driver.AcpSession, "close", orig_close)
        monkeypatch.setattr(grants, "issue_chat", orig_issue_chat)


async def test_acp_parallel_ephemeral_forks_with_tools_and_cleanup(runtime, monkeypatch):
    from database import ChatItem

    runtime.agy.script([
        [{"text": "Parent ready."}],
        [{"tool": "emit_draft", "args": {"draft": "one"}}, {"text": "Draft one ready"}],
        [{"tool": "emit_draft", "args": {"draft": "two"}}, {"text": "Draft two ready"}],
        [{"text": "Zero-tool fork ready"}],
        [{"text": "Cancel during cleanup"}],
    ])
    chat_id = await _create_chat(runtime.client, "Agy Ephemeral Parent", AGY_SLUG)
    await _send_and_wait(runtime, chat_id, "Setup parent context.")

    db = await _db()
    async with db.async_session_maker() as session:
        parent_row = await sessions.current(session, chat_id, driver=ACP_DRIVER)
        assert parent_row is not None
        parent_sid = parent_row.vendor_session_id
        before_count = int(await session.scalar(select(func.count(ChatItem.id)).where(ChatItem.chat_id == chat_id)) or 0)

    seen_a: list[dict] = []
    seen_b: list[dict] = []

    def make_emit_tool(bucket: list[dict]) -> hosts.CallerTool:
        async def emit_handler(args: dict) -> str:
            bucket.append(args)
            return "recorded"

        return hosts.CallerTool(
            name="emit_draft", description="Emit a draft",
            parameters={"type": "object", "properties": {"draft": {"type": "string"}}, "required": ["draft"]},
            handler=emit_handler,
        )

    res1, res2 = await asyncio.gather(
        scoped.run_forked_turn("default", chat_id, "Fork A", caller_tools=[make_emit_tool(seen_a)]),
        scoped.run_forked_turn("default", chat_id, "Fork B", caller_tools=[make_emit_tool(seen_b)]),
    )
    res_plain = await scoped.run_forked_turn("default", chat_id, "Fork plain")

    assert res1.forked is True and res2.forked is True and res_plain.forked is True
    assert {res1.text, res2.text} == {"Draft one ready", "Draft two ready"}
    assert res_plain.text == "Zero-tool fork ready"
    # Per-grant isolation: each fork's handler received exactly one call, never crossed.
    assert len(seen_a) == 1 and len(seen_b) == 1
    assert {seen_a[0]["draft"], seen_b[0]["draft"]} == {"one", "two"}
    assert len(res1.tool_calls) == 1 and len(res2.tool_calls) == 1
    assert res_plain.tool_calls == []

    # All three forked off parent_sid, and every ephemeral fork ID was cleaned up (parent untouched!)
    fork_events = runtime.agy.log("session/fork")
    assert len(fork_events) == 3
    fork_ids = {e["forked_session_id"] for e in fork_events}
    assert all(e["source_session_id"] == parent_sid for e in fork_events)
    assert parent_sid not in fork_ids

    clean_events = runtime.agy.log("clean")
    cleaned_ids = {cid for e in clean_events for cid in e["ids"]}
    assert fork_ids <= cleaned_ids
    assert parent_sid not in cleaned_ids

    # Cancellation during ephemeral cleanup still finishes forget_session AND propagates CancelledError.
    from agent_runtime.drivers import acp as acp_driver

    orig_forget = acp_driver.forget_session
    in_forget = asyncio.Event()
    release_forget = asyncio.Event()
    paused_sid: list[str] = []

    async def gated_forget(program, store, session_id, declared, *args, **kwargs):
        paused_sid.append(session_id)
        in_forget.set()
        await release_forget.wait()
        return await orig_forget(program, store, session_id, declared, *args, **kwargs)

    monkeypatch.setattr(acp_driver, "forget_session", gated_forget)
    clean_before_cancel = len(runtime.agy.log("clean"))
    try:
        cancel_task = asyncio.create_task(
            scoped.run_forked_turn("default", chat_id, "Fork cancel during cleanup")
        )
        await asyncio.wait_for(in_forget.wait(), 10)
        assert paused_sid and paused_sid[0] != parent_sid
        cancel_task.cancel()
        await asyncio.sleep(0.05)
        release_forget.set()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task
        cleaned_cancel = await runtime.agy.wait("clean", count=clean_before_cancel + 1)
        assert any(paused_sid[0] in entry["ids"] for entry in cleaned_cancel[clean_before_cancel:])
    finally:
        release_forget.set()
        monkeypatch.setattr(acp_driver, "forget_session", orig_forget)

    async with db.async_session_maker() as session:
        after_count = int(await session.scalar(select(func.count(ChatItem.id)).where(ChatItem.chat_id == chat_id)) or 0)
    assert after_count == before_count


# -- 4. Real Claude Code binary + FakeModelServer end-to-end tests ---------------------------


@needs_claude
async def test_claude_cross_cwd_head_and_mid_chat_branch_and_delete(runtime, fake):
    from database import ChatItem

    chat_id = await _create_chat(runtime.client, "Claude Origin", CLAUDE_SLUG)
    fake.script(
        Reply(text="Acknowledged CANARY-TURN-1."),
        Reply(text="Acknowledged CANARY-TURN-2."),
    )
    await _send_and_wait(runtime, chat_id, "Remember CANARY-TURN-1.")

    # Branch at head after Turn 1 BEFORE parent advances to Turn 2 (S2).
    r_turn1_head = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r_turn1_head.status_code == 200
    turn1_head_id = r_turn1_head.json()["id"]

    await _send_and_wait(runtime, chat_id, "Remember CANARY-TURN-2.")

    # First turn on the Turn-1 head branch must natively pin to Turn 1 and NOT leak CANARY-TURN-2!
    fake.script(Reply(text="Turn-1 head fork stayed pinned."))
    before_pinned = len(fake.main_requests())
    await _send_and_wait(runtime, turn1_head_id, "What do you remember from turn 1?")
    pinned_req = fake.main_requests()[before_pinned]
    assert "CANARY-TURN-1" in pinned_req.raw
    assert "CANARY-TURN-2" not in pinned_req.raw
    assert "<conversation-so-far>" not in pinned_req.raw

    db = await _db()
    async with db.async_session_maker() as session:
        parent_row = await sessions.current(session, chat_id, driver="claude")
        assert parent_row is not None and parent_row.vendor_session_id
        parent_files = json.loads(parent_row.transcript_files or "[]")
        parent_jsonl = next(Path(p) for p in parent_files if p.endswith(".jsonl"))
        assert parent_jsonl.is_file()
        items = (await session.execute(
            select(ChatItem).where(ChatItem.chat_id == chat_id).order_by(ChatItem.id)
        )).scalars().all()
        first_assistant = next(i for i in items if i.item_type == "assistant_message" and "CANARY-TURN-1" in (i.message_text or ""))

    # 1. Head branch (different chat_id => different workspace cwd!)
    r_head = await runtime.client.post(f"/api/chats/{chat_id}/branch")
    assert r_head.status_code == 200
    head_id = r_head.json()["id"]

    fake.script(Reply(text="Head fork remembers both."))
    before = len(fake.main_requests())
    await _send_and_wait(runtime, head_id, "What do you remember?")

    head_req = fake.main_requests()[before]
    assert "CANARY-TURN-1" in head_req.raw
    assert "CANARY-TURN-2" in head_req.raw
    assert "<conversation-so-far>" not in head_req.raw

    async with db.async_session_maker() as session:
        head_row = await sessions.current(session, head_id, driver="claude")
        assert head_row is not None and head_row.vendor_session_id != parent_row.vendor_session_id
        head_files = json.loads(head_row.transcript_files or "[]")
        head_jsonl = next(Path(p) for p in head_files if p.endswith(".jsonl"))
        assert head_jsonl.is_file() and head_jsonl != parent_jsonl

    # Deleting head branch removes ONLY its own JSONL; parent JSONL stays intact!
    del_r = await runtime.client.delete(f"/api/chats/{head_id}")
    assert del_r.status_code == 200
    assert not head_jsonl.exists()
    assert parent_jsonl.is_file()

    # 2. Mid-chat anchored branch: turn 1 present, turn 2 absent, no <conversation-so-far>!
    r_mid = await runtime.client.post(f"/api/chats/{chat_id}/branch?from_chatitem_id={first_assistant.id}")
    assert r_mid.status_code == 200
    mid_id = r_mid.json()["id"]

    fake.script(Reply(text="Mid fork remembers only turn 1."))
    before_mid = len(fake.main_requests())
    await _send_and_wait(runtime, mid_id, "What do you remember now?")

    mid_req = fake.main_requests()[before_mid]
    assert "CANARY-TURN-1" in mid_req.raw
    assert "CANARY-TURN-2" not in mid_req.raw
    assert "<conversation-so-far>" not in mid_req.raw


@needs_claude
async def test_claude_parallel_ephemeral_forks_and_zero_leftover_files(runtime, fake, claude_sandbox):
    from database import ChatItem

    chat_id = await _create_chat(runtime.client, "Claude Ephemeral Parent", CLAUDE_SLUG)
    fake.script(Reply(text="Parent saved CLAUDE-FORK-CANARY."))
    await _send_and_wait(runtime, chat_id, "Remember CLAUDE-FORK-CANARY.")

    db = await _db()
    async with db.async_session_maker() as session:
        before_count = int(await session.scalar(select(func.count(ChatItem.id)).where(ChatItem.chat_id == chat_id)) or 0)

    projects_root = claude_sandbox / "config" / "projects"
    jsonl_before = set(projects_root.rglob("*.jsonl"))

    tool_seen: list[dict] = []

    async def save_pick(args: dict) -> str:
        tool_seen.append(args)
        return "saved"

    pick_tool = hosts.CallerTool(
        name="save_pick", description="Save pick",
        parameters={"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
        handler=save_pick,
    )

    def handle_fork(req):
        body = json.loads(req.raw)
        has_result = any(
            isinstance(block, dict) and block.get("type") == "tool_result"
            for msg in body.get("messages", [])
            for block in (msg.get("content") if isinstance(msg.get("content"), list) else [])
        )
        added_tools = {
            ((block.get("tool") or {}).get("definition") or {}).get("name")
            for msg in body.get("messages", [])
            for block in (msg.get("content") if isinstance(msg.get("content"), list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_addition"
        }
        offered = set(req.tool_names()) | added_tools
        if q("save_pick") in offered and not has_result:
            return Reply(tool_calls=[ToolCall(q("save_pick"), {"label": "alpha"})])
        if "ZERO-TOOL" in req.raw:
            return Reply(text="Zero-tool fork done.")
        return Reply(text="Tool fork done.")

    fake.script(handle_fork, handle_fork, handle_fork)
    before_reqs = len(fake.main_requests())

    res_plain, res_tool = await asyncio.gather(
        scoped.run_forked_turn("default", chat_id, f"{FORK_TAG} ZERO-TOOL write a line"),
        scoped.run_forked_turn("default", chat_id, f"{FORK_TAG} WITH-TOOL call save_pick", caller_tools=[pick_tool]),
    )

    assert res_plain.forked is True and res_plain.text == "Zero-tool fork done."
    assert res_tool.forked is True and res_tool.text == "Tool fork done."
    assert tool_seen == [{"label": "alpha"}]
    assert len(res_tool.tool_calls) == 1 and res_tool.tool_calls[0].name == "save_pick"

    fork_reqs = fake.main_requests()[before_reqs:]
    assert len(fork_reqs) >= 3
    for req in fork_reqs:
        assert "CLAUDE-FORK-CANARY" in req.raw
        assert "<conversation-so-far>" not in req.raw

    # Zero leftover fork JSONL files and zero parent ChatItem writes!
    jsonl_after = set(projects_root.rglob("*.jsonl"))
    assert jsonl_after == jsonl_before

    async with db.async_session_maker() as session:
        after_count = int(await session.scalar(select(func.count(ChatItem.id)).where(ChatItem.chat_id == chat_id)) or 0)
    assert after_count == before_count
