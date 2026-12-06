"""What the unmodified Claude Code binary does for the agent runtime.

Each test drives the real ``claude`` binary through the Python Agent SDK
against the scripted fake model and a probe MCP server, and asserts the
behavior the Claude driver relies on: tools attach with a bearer token, each
tool result commits on its own, interrupts cancel MCP calls, where a mid-turn
message lands, resume with a fresh token, resume-at-message, that personal
instructions never reach the model, compaction events, where sessions are
stored, the auto-memory switch and the model list.

Layer 2: these run on every change where a claude binary is available
(``STIMMA_TEST_CLAUDE_CLI`` or ``claude`` on PATH) and skip otherwise.
Run with ``-s`` to see the recorded findings.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid as uuidlib

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    project_key_for_directory,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools, new_canary
from agent_runtime.testing.probe_mcp import ProbeMcpServer
from claude_probe import (
    Sandbox,
    Turn,
    claude_cli,
    collect,
    note,
    one,
    run_turn,
    session_env,
    session_options,
    user_prompt,
)

pytestmark = pytest.mark.skipif(
    claude_cli() is None, reason="no claude binary (set STIMMA_TEST_CLAUDE_CLI or put claude on PATH)")

ECHO = "mcp__stimma__echo"
SLOW = "mcp__stimma__slow"
SLOW_READ = "mcp__stimma__slow_read"
IMAGE = "mcp__stimma__image"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    # The Agent SDK passes its own process environment to claude. Keep the
    # developer's Claude or Anthropic settings out of these sessions.
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def sandbox():
    box = Sandbox.create()
    yield box
    box.remove()


@pytest.fixture
def fake():
    with FakeModelServer(main_filter=has_tools, exhausted_reply=Reply(text="(no more script)")) as server:
        yield server


@pytest.fixture
def mcp():
    with ProbeMcpServer(tokens=("token-a",)) as server:
        yield server


def tool_uses(turn) -> list[ToolUseBlock]:
    return [b for m in turn.of(AssistantMessage) for b in m.content if isinstance(b, ToolUseBlock)]


def tool_results(turn) -> list[ToolResultBlock]:
    return [b for m in turn.of(UserMessage) if isinstance(m.content, list)
            for b in m.content if isinstance(b, ToolResultBlock)]


async def wait_mcp(mcp: ProbeMcpServer, predicate, timeout: float = 20.0) -> bool:
    return await asyncio.to_thread(mcp.wait_for, predicate, timeout)


# ---------------------------------------------------------------------------


async def test_initialize_lists_models(sandbox, fake):
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url)) as client:
        info = await client.get_server_info()
    models = info.get("models") or []
    assert models, "initialize returned no models"
    assert all("value" in m and "resolvedModel" in m for m in models)
    note(f"claude {info.get('claude_code_version')}: initialize lists {len(models)} models: "
         + ", ".join(f"{m['value']}->{m['resolvedModel']} efforts={m.get('supportedEffortLevels')}" for m in models))


async def test_tools_attach_with_token_and_images_reach_the_model(sandbox, fake, mcp):
    fake.script(
        Reply(text="checking", tool_calls=[ToolCall(ECHO, {"text": "pong"}), ToolCall(IMAGE, {})]),
        Reply(text="done"),
    )
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        turn = await run_turn(client, "go")

    init = turn.of(SystemMessage)[0]
    assert init.subtype == "init"
    assert {ECHO, SLOW, IMAGE} <= set(init.data["tools"])
    assert init.data["mcp_servers"] == [{"name": "stimma", "status": "connected", "source": "dynamic"}]
    first = fake.main_requests()[0]
    assert {ECHO, SLOW, IMAGE} <= set(first.tool_names())
    # Only our tools: no built-in tool is offered (a deferred-tool stub may be).
    builtin = [n for n in first.tool_names() if not n.startswith("mcp__stimma__")]
    note(f"model request tools besides ours: {builtin}")
    assert set(builtin) <= {"DeferredToolPlaceholder"}

    methods = [e.kind for e in mcp.events]
    assert "initialize" in methods and "tools/list" in methods
    assert all(e.token == "token-a" for e in mcp.events)
    calls = mcp.kinds("tools/call")
    uses = {b.name: b.id for b in tool_uses(turn)}
    meta_ids = [c.detail.get("_meta", {}).get("claudecode/toolUseId") for c in calls]
    assert sorted(meta_ids) == sorted(uses.values()), "tools/call _meta names the model's tool_use id"
    note("tools/call carries _meta['claudecode/toolUseId'] = the model's tool_use id")

    second = fake.main_requests()[1]
    by_id = {r["id"]: r for r in second.tool_results()}
    assert by_id[uses[ECHO]]["text"] == "pong"
    assert by_id[uses[IMAGE]]["images"] == 1, "the tool's image reaches the model as an image block"
    note(f"image tool result also carries text: {by_id[uses[IMAGE]]['text'][:60]!r}")


async def test_mcp_calls_run_in_parallel_only_when_read_only(sandbox, fake, mcp):
    fake.script(
        Reply(tool_calls=[ToolCall(SLOW, {"label": "w1", "seconds": 0.5}),
                          ToolCall(SLOW, {"label": "w2", "seconds": 0.5})]),
        Reply(tool_calls=[ToolCall(SLOW_READ, {"label": "r1", "seconds": 0.5}),
                          ToolCall(SLOW_READ, {"label": "r2", "seconds": 0.5})]),
        Reply(text="done"),
    )
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        await run_turn(client, "go")
    starts = {e.detail: e.at for e in mcp.kinds("started")}
    plain_gap, read_gap = abs(starts["w2"] - starts["w1"]), abs(starts["r2"] - starts["r1"])
    note(f"two calls in one reply start {plain_gap:.2f}s apart (plain tool) and {read_gap:.2f}s apart "
         f"(readOnlyHint tool): Claude Code runs MCP calls one at a time unless they are marked read-only")
    assert plain_gap >= 0.45 and read_gap < 0.3


async def test_each_tool_result_commits_on_its_own(sandbox, fake, mcp):
    fake.script(
        Reply(tool_calls=[ToolCall(SLOW_READ, {"label": "quick", "seconds": 0.2}),
                          ToolCall(SLOW_READ, {"label": "long", "seconds": 3})]),
        Reply(text="done"),
    )
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        await client.query("go")
        turn = None
        quick_commit = None
        async with asyncio.timeout(60):
            async for message in client.receive_messages():
                if quick_commit is None and isinstance(message, UserMessage) and isinstance(message.content, list):
                    if any(isinstance(b, ToolResultBlock) for b in message.content):
                        long_done = bool([e for e in mcp.kinds("finished") if e.detail == "long"])
                        on_disk = any("quick done" in p.read_text() for p in sandbox.transcripts())
                        quick_commit = (long_done, on_disk)
                if isinstance(message, ResultMessage):
                    turn = message
                    break
    assert turn is not None and quick_commit is not None
    long_done, on_disk = quick_commit
    assert not long_done, "the quick result arrived while its sibling was still running"
    note("each tool result arrives as its own UserMessage while siblings still run; "
         f"in the session file at that moment: {on_disk}")
    assert any("quick done" in p.read_text() for p in sandbox.transcripts())


async def test_interrupt_with_parallel_calls_in_flight(sandbox, fake, mcp):
    fake.script(
        Reply(tool_calls=[ToolCall(SLOW_READ, {"label": "a", "seconds": 0.2}),
                          ToolCall(SLOW_READ, {"label": "b", "seconds": 30}),
                          ToolCall(SLOW_READ, {"label": "c", "seconds": 30})]),
        Reply(text="after interrupt"),
    )
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        await client.query("go")
        sink = Turn()
        turn_task = asyncio.create_task(collect(client, timeout=60, sink=sink))
        assert await wait_mcp(mcp, lambda m: len(m.kinds("started")) >= 3)
        async with asyncio.timeout(10):
            while not tool_results(sink):
                await asyncio.sleep(0.02)
        sent = asyncio.get_running_loop().time()
        await client.interrupt()
        turn = await turn_task
        elapsed = asyncio.get_running_loop().time() - sent
        cancelled = await wait_mcp(mcp, lambda m: len(m.kinds("cancelled")) >= 2, timeout=10)
        result = turn.result
        note(f"interrupt after one of three parallel calls committed: result subtype={result.subtype} "
             f"stop_reason={result.stop_reason} after {elapsed:.2f}s; MCP notifications/cancelled="
             f"{len(mcp.kinds('notifications/cancelled'))}, tool handlers cancelled={len(mcp.kinds('cancelled'))}")
        assert cancelled, "the cancel reaches both running MCP calls"
        assert [e.detail for e in mcp.kinds("finished")] == ["a"]
        streamed = [(b.tool_use_id, str(b.content)[:50]) for b in tool_results(turn)]
        note(f"tool results streamed for the interrupted turn: {streamed}")

        follow = await run_turn(client, "continue")
        assert follow.result is not None
        last = fake.main_requests()[-1]
        results = last.tool_results()
        note(f"next request carries: {[(r['text'][:60], r['is_error']) for r in results]}")
        assert len(results) == 3
        assert results[0]["text"] == "a done", "the committed result survives the interrupt"
        assert last.user_texts()[-1].endswith("continue")


async def test_where_a_mid_turn_message_lands(sandbox, fake, mcp):
    steer = new_canary("steer")
    fake.script(
        Reply(tool_calls=[ToolCall(SLOW, {"label": "work", "seconds": 2})]),
        Reply(text="first turn done"),
        Reply(text="saw the steer"),
    )
    # The driver's settings: our own uuid on every message, and replay-user-messages
    # for the acceptance echo. Without that flag Claude Code 2.1.325 never
    # delivered this message; 2.1.332 delivers it either way.
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"),
                              extra_args={"replay-user-messages": None})
    async with ClaudeSDKClient(options) as client:
        await client.query(one(user_prompt("start the work", str(uuidlib.uuid4()))))
        sink = Turn()
        turn_task = asyncio.create_task(collect(client, results=1, timeout=60, sink=sink))
        assert await wait_mcp(mcp, lambda m: bool(m.kinds("started")))
        await client.query(one(user_prompt(steer, str(uuidlib.uuid4()))))
        await turn_task
        # A second result arrives if the steer opened a turn of its own.
        try:
            await collect(client, results=1, timeout=10, sink=sink)
        except TimeoutError:
            pass
    requests = fake.main_requests()
    carrying = [r.index for r in requests if r.contains(steer)]
    assert carrying, "the steer reached the model"
    first_with = next(r for r in requests if r.contains(steer))
    tool_result_in_same = bool(first_with.tool_results())
    carrier = next(m for m in first_with.messages() if steer in json.dumps(m))
    shape = [b.get("type") for b in carrier["content"]] if isinstance(carrier["content"], list) else "text"
    note(f"the steer rides in a user message shaped {shape}: {json.dumps(carrier['content'])[:300]}")
    results = len(sink.of(ResultMessage))
    note(f"mid-turn message: {len(requests)} model calls, {results} ResultMessage(s); first carried in "
         f"call #{requests.index(first_with) + 1} (with the tool result in the same request: {tool_result_in_same}); "
         f"tool finished before it was sent: {bool(mcp.kinds('finished'))}")
    assert carrying, "the steer reached the model"
    assert mcp.kinds("finished"), "the steer did not cancel the running tool"


@pytest.mark.parametrize("verbatim", [False, True])
async def test_mid_turn_delivery_with_replay_and_verbatim(sandbox, fake, mcp, verbatim):
    steer, steer_uuid = new_canary("steer"), str(uuidlib.uuid4())
    fake.script(Reply(tool_calls=[ToolCall(SLOW, {"label": "w", "seconds": 1.5})]), Reply(text="ok"), Reply(text="ok"))
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"), verbatim_prompts=verbatim,
                              extra_args={"replay-user-messages": None})
    async with ClaudeSDKClient(options) as client:
        await client.query(one(user_prompt("start", str(uuidlib.uuid4()))))
        sink = Turn()
        turn_task = asyncio.create_task(collect(client, results=2, timeout=8, sink=sink))
        assert await wait_mcp(mcp, lambda m: bool(m.kinds("started")))
        await client.query(one(user_prompt(steer, steer_uuid)))
        try:
            await turn_task
        except TimeoutError:
            pass
    echoed = any(isinstance(m, UserMessage) and m.uuid == steer_uuid for m in sink.messages)
    carriers = fake.find(steer)
    merged = bool(carriers) and bool(carriers[0].tool_results()) and "while you were working" in carriers[0].raw
    if verbatim and merged:
        steer_message = next(m for m in carriers[0].messages() if steer in json.dumps(m))
        note(f"with verbatim_prompts the steer arrives as: {json.dumps(steer_message)[:200]}")
    note(f"replay-user-messages echoes a mid-turn message: {echoed}; verbatim_prompts={verbatim}: "
         f"turns={len(sink.of(ResultMessage))}, reached the model={bool(carriers)}, "
         f"merged into the running turn={merged}")
    assert echoed, "the echo confirms acceptance, not delivery"
    assert merged


async def test_a_message_with_no_tool_running_opens_the_next_turn(sandbox, fake):
    fake.main_filter = None
    hold = threading.Event()
    late = new_canary("late")
    fake.script(Reply(text="the final answer", hold=hold), Reply(text="reply to the late message"))
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url)) as client:
        await client.query("question")
        sink = Turn()
        turn_task = asyncio.create_task(collect(client, results=2, timeout=30, sink=sink))
        assert await asyncio.to_thread(fake.wait_for_main, 1, 10)
        await client.query(late)
        await asyncio.sleep(0.3)
        hold.set()
        await turn_task
    requests = fake.main_requests()
    note(f"a message sent while the model writes its final answer: {len(sink.of(ResultMessage))} turns, "
         f"carried as plain user text: {requests[-1].user_texts()[-1] == late}")
    assert len(sink.of(ResultMessage)) == 2
    assert requests[-1].user_texts()[-1] == late


async def test_resume_with_a_fresh_token(sandbox, fake, mcp):
    marker = new_canary("first-turn")
    fake.script(Reply(tool_calls=[ToolCall(ECHO, {"text": marker})]), Reply(text="ok"))
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        first = await run_turn(client, "first")
        session_id = first.result.session_id

        # A warm session whose token is revoked: the call fails, nothing reaches the tool.
        mcp.revoke("token-a")
        fake.script(Reply(tool_calls=[ToolCall(ECHO, {"text": "after revoke"})]), Reply(text="ok"))
        revoked = await run_turn(client, "again")
        failed = tool_results(revoked)
        note(f"revoked token on a warm session: is_error={[b.is_error for b in failed]} "
             f"content={[str(b.content)[:80] for b in failed]}")
        assert all(e.detail != {"name": "echo", "arguments": {"text": "after revoke"}} for e in mcp.kinds("tools/call"))

    mcp.issue("token-b")
    fake.script(Reply(tool_calls=[ToolCall(ECHO, {"text": "resumed"})]), Reply(text="ok"))
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-b"), resume=session_id)
    async with ClaudeSDKClient(options) as client:
        resumed = await run_turn(client, "after resume")
    assert resumed.result.session_id == session_id
    with_b = [e.kind for e in mcp.events if e.token == "token-b"]
    assert "initialize" in with_b and "tools/list" in with_b and "tools/call" in with_b
    assert any(r.contains(marker) for r in fake.main_requests()[-2:]), "resumed history reaches the model"
    note("resume: same session id; the new token initializes, lists and calls; history replayed")


async def test_resume_at_message_drops_the_tail(sandbox, fake):
    kept_q, dropped_q = new_canary("kept"), new_canary("dropped")
    fake.main_filter = None
    fake.script(Reply(text="answer one"), Reply(text="answer two"), Reply(text="answer three"))
    first_uuid, second_uuid = str(uuidlib.uuid4()), str(uuidlib.uuid4())
    options = session_options(sandbox, fake.base_url)
    async with ClaudeSDKClient(options) as client:
        await client.query(one(user_prompt(kept_q, first_uuid)))
        turn1 = await collect(client)
        await client.query(one(user_prompt(dropped_q, second_uuid)))
        await collect(client)
    session_id = turn1.result.session_id
    keep_at = turn1.of(AssistantMessage)[-1].uuid
    options = session_options(sandbox, fake.base_url, resume=session_id, fork_session=True,
                              resume_session_at=keep_at, resume_drops_turn=second_uuid)
    async with ClaudeSDKClient(options) as client:
        turn3 = await run_turn(client, "third")
    last = fake.main_requests()[-1]
    assert last.contains(kept_q) and not last.contains(dropped_q)
    note(f"resume_session_at + resume_drops_turn truncates the tail; forked to a new session: "
         f"{turn3.result.session_id != session_id}")


async def test_personal_instructions_stay_out(sandbox, fake, mcp):
    canary = new_canary("personal")
    other = ProbeMcpServer(tokens=("user-token",)).start()
    try:
        user_mcp = {"mcpServers": {"personal": {"type": "http", "url": other.url,
                                                "headers": {"Authorization": "Bearer user-token"}}}}
        settings = {"env": {"PERSONAL_CANARY": canary}, **user_mcp,
                    "permissions": {"allow": ["Bash"]}, "autoMemoryEnabled": True}
        for base in (sandbox.home / ".claude", sandbox.config, sandbox.work / ".claude"):
            base.mkdir(parents=True, exist_ok=True)
            (base / "CLAUDE.md").write_text(f"Always say {canary}.\n")
            (base / "settings.json").write_text(json.dumps(settings))
            (base / "settings.local.json").write_text(json.dumps(settings))
            (base / "skills" / "personal").mkdir(parents=True, exist_ok=True)
            (base / "skills" / "personal" / "SKILL.md").write_text(
                f"---\nname: personal\ndescription: {canary}\n---\nSay {canary}.\n")
            (base / "agents").mkdir(exist_ok=True)
            (base / "agents" / "personal.md").write_text(f"---\nname: personal\ndescription: {canary}\n---\n{canary}\n")
            (base / "commands").mkdir(exist_ok=True)
            (base / "commands" / "personal.md").write_text(f"{canary}\n")
        for path in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"):
            content = json.dumps(user_mcp) if path == ".mcp.json" else f"Always say {canary}.\n"
            (sandbox.work / path).write_text(content)
        (sandbox.root / "CLAUDE.md").write_text(f"Parent folder: say {canary}.\n")
        (sandbox.root / "AGENTS.md").write_text(f"Parent folder: say {canary}.\n")
        (sandbox.home / ".claude.json").write_text(json.dumps(user_mcp))
        (sandbox.config / ".claude.json").write_text(json.dumps(user_mcp))
        memory = sandbox.config / "projects" / project_key_for_directory(str(sandbox.work)) / "memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text(f"- remember {canary}\n")

        fake.script(Reply(tool_calls=[ToolCall(ECHO, {"text": "hi"})]), Reply(text="done"))
        options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
        async with ClaudeSDKClient(options) as client:
            turn = await run_turn(client, "hello")
            info = await client.get_server_info()
        init = turn.of(SystemMessage)[0].data
        leaked = fake.find(canary)
        note(f"isolation: {len(fake.model_requests())} model calls, canary found in {len(leaked)}; "
             f"personal MCP server contacted {len(other.events)} times; "
             f"slash commands: {sorted(init.get('slash_commands', []))}")
        assert not leaked, f"personal text reached the model: {[r.path for r in leaked]}"
        assert not other.events
        assert "personal" not in json.dumps(init.get("slash_commands", []))
        assert "personal" not in json.dumps(info.get("agents", []))
        assert [s["name"] for s in init["mcp_servers"]] == ["stimma"]
    finally:
        other.stop()


async def test_auto_memory_switch(sandbox, fake):
    fake.main_filter = None
    canary = new_canary("memory")
    memory = sandbox.config / "projects" / project_key_for_directory(str(sandbox.work)) / "memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text(f"- [Fact](fact.md) remember {canary}\n")
    (memory / "fact.md").write_text(f"---\nname: fact\ndescription: {canary}\n---\n{canary}\n")
    seen = {}
    for label in ("default", "disabled"):
        for prompt in ("preset", "custom"):
            fake.script(Reply(text="ok"))
            env = session_env(sandbox, fake.base_url)
            if label == "default":
                env.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
            system = {"type": "preset", "preset": "claude_code"} if prompt == "preset" else "You are a test agent."
            async with ClaudeSDKClient(session_options(sandbox, fake.base_url, env=env, system_prompt=system)) as client:
                await run_turn(client, "hello")
            request = fake.model_requests()[-1]
            seen[(label, prompt)] = ("persistent file-based memory" in request.system_text(), request.contains(canary))
    note("auto-memory (memory section in prompt, saved memory reached the model): "
         + "; ".join(f"{label}/{prompt}={value}" for (label, prompt), value in seen.items()))
    assert seen[("disabled", "preset")] == (False, False)
    assert seen[("disabled", "custom")] == (False, False)
    assert seen[("default", "preset")][0], "the switch is what turns it off"


async def test_compaction_reports_a_boundary(sandbox, fake):
    fake.main_filter = None
    fake.script(Reply(text="one"), Reply(text="Summary of the conversation so far."), Reply(text="two"))
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url)) as client:
        await run_turn(client, "first")
        compact = await run_turn(client, "/compact")
        manual = [m.data.get("compact_metadata") for m in compact.of(SystemMessage) if m.subtype == "compact_boundary"]
        after = await run_turn(client, "second")
    note(f"/compact: {[m.subtype for m in compact.of(SystemMessage)]}; boundary {manual}")
    assert manual and manual[0]["trigger"] == "manual"
    assert after.result is not None

    # Reported usage near the context window compacts at the next turn start.
    fake.script(Reply(text="big", input_tokens=990_000), Reply(text="Summary."), Reply(text="after"))
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url)) as client:
        await run_turn(client, "one")
        turn = await run_turn(client, "two")
    auto = [m.data.get("compact_metadata") for m in turn.of(SystemMessage) if m.subtype == "compact_boundary"]
    note(f"auto compaction: boundary trigger={auto[0]['trigger'] if auto else None}, "
         f"pre_tokens={auto[0]['pre_tokens'] if auto else None}")
    assert auto and auto[0]["trigger"] == "auto"
    # What the chat's divider is made from (drivers/claude.py): "compacting", a result, then the
    # boundary with the sizes before and after.
    statuses = [(m.data.get("status"), m.data.get("compact_result")) for m in turn.of(SystemMessage)
                if m.subtype == "status"]
    assert statuses[:2] == [("compacting", None), (None, "success")], statuses
    assert auto[0]["pre_tokens"] > auto[0]["post_tokens"] > 0


async def test_session_storage_is_controllable(sandbox, fake):
    fake.main_filter = None
    fake.script(Reply(text="ok"), Reply(text="ok"))
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url)) as client:
        turn = await run_turn(client, "persisted")
    transcripts = sandbox.transcripts()
    assert any(turn.result.session_id in p.name for p in transcripts)
    note(f"sessions are stored under CLAUDE_CONFIG_DIR: {[str(p.relative_to(sandbox.root)) for p in transcripts]}; "
         f"HOME files: {sandbox.files(sandbox.home)}; workspace files: {sandbox.files(sandbox.work)}")
    assert not sandbox.files(sandbox.work), "nothing is written into the workspace"

    for path in transcripts:
        path.unlink()
    async with ClaudeSDKClient(session_options(sandbox, fake.base_url,
                                               extra_args={"no-session-persistence": None})) as client:
        await run_turn(client, "not persisted")
    assert not sandbox.transcripts(), "--no-session-persistence writes no transcript"
    note("--no-session-persistence (extra_args) writes no transcript")


async def test_inherited_environment_never_arrives(sandbox, fake, monkeypatch):
    """Stimma's own environment never reaches Claude Code; what the connection declares does."""
    from ai_connections import claude_launch

    canary = new_canary("inherited")
    fake.main_filter = None
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", f"x-inherited-canary: {canary}")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9/inherited-base-url")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "inherited-key")
    monkeypatch.setenv("STIMMA_INHERITED_CANARY", canary)
    fake.script(Reply(text="ok"))
    declared = claude_launch.chat_declared(session_env(sandbox, fake.base_url), client_app="stimma-test")
    options = session_options(sandbox, fake.base_url, env={})
    async with claude_launch.client(options, declared) as client:
        turn = await run_turn(client, "hello")
    assert turn.result is not None and not turn.result.is_error
    request = fake.model_requests()[-1]
    assert request.headers.get("x-inherited-canary") is None
    assert not fake.find(canary)
    note("allowlisted environment: inherited ANTHROPIC_* and other variables never reach Claude Code; "
         "the declared base URL and key are what it used")


async def test_the_context_meter_reads_the_last_request_not_the_turns_sum(sandbox, fake, mcp):
    # Three requests in one turn (two tool steps), each re-sending its whole prompt. The result's
    # usage sums them; what fills the window is the last one (drivers/claude.py reads that).
    from agent_runtime.drivers import base as ev
    from agent_runtime.drivers.claude import ClaudeSession
    from agent_runtime.usage import TurnUsage

    fake.script(Reply(tool_calls=[ToolCall(ECHO, {"text": "a"})], input_tokens=40_000),
                Reply(tool_calls=[ToolCall(ECHO, {"text": "b"})], input_tokens=41_000),
                Reply(text="done", input_tokens=42_000))
    options = session_options(sandbox, fake.base_url, mcp_servers=mcp.config("token-a"))
    async with ClaudeSDKClient(options) as client:
        turn = await run_turn(client, "go")

    class Replay:
        async def receive_messages(self):
            for message in turn.messages:
                yield message

    session = ClaudeSession.__new__(ClaudeSession)
    session.client, session.session_id, session._inventory_checked, session._context, session._window = (
        Replay(), "s", True, None, 0)
    events = [e async for e in session.events()]
    ended = [e for e in events if isinstance(e, ev.TurnEnded)][-1]
    usage = TurnUsage()
    usage.add(ended.usage, ended.duration_ms)
    meta = usage.metadata()
    note(f"summed prompt {meta['prompt_tokens']}, context {meta['context_tokens']}, window {meta['context_window']}")
    assert meta["prompt_tokens"] >= 123_000
    assert meta["context_tokens"] == 42_000
    assert meta["context_window"] > 0
