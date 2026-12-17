"""The ACP driver against a scripted stand-in for ``agy acp`` and a small MCP server.

Layer 2 for Antigravity: the driver starts the fake agent as a subprocess
through the same launch path it uses for agy (allowlisted environment,
``acp --process-per-session``), the fake attaches to the probe MCP server over
HTTP with the session's bearer token, and each test scripts one or more turns.
No Antigravity account or plan is involved.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_runtime.drivers import acp
from agent_runtime.drivers import base as ev
from agent_runtime.testing.fake_acp_agent import write_launcher
from agent_runtime.testing.probe_mcp import ProbeMcpServer

TOKEN = "token-acp"
TOOLS = ["echo", "slow", "slow_read", "image"]
SYSTEM = "You are Stimma's studio agent. Canary: SYS-7f3a."


@pytest.fixture(scope="module")
def mcp_server():
    with ProbeMcpServer(tokens=(TOKEN,)) as server:
        yield server


class Fake:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.program = write_launcher(root / "bin")
        self.script_path = root / "script.json"
        self.log_path = root / "log.jsonl"
        self.work = root / "work"
        self.home = root / "home"
        self.work.mkdir()
        self.home.mkdir()
        self.script()

    def script(self, turns=None, **conf) -> None:
        self.script_path.write_text(json.dumps({"turns": turns or [], **conf}))
        Path(f"{self.script_path}.pos").unlink(missing_ok=True)

    def log(self, event: str | None = None) -> list[dict]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]
        return [r for r in rows if event is None or r["event"] == event]

    def spec(self, mcp_url: str, **kwargs) -> ev.SessionSpec:
        declared = {"HOME": str(self.home), "FAKE_ACP_SCRIPT": str(self.script_path),
                    "FAKE_ACP_LOG": str(self.log_path), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        fields = dict(program=str(self.program), declared_env=declared, cwd=str(self.work), system_prompt=SYSTEM,
                      mcp_url=mcp_url, mcp_token=TOKEN, tool_names=TOOLS, model="gemini-4-neon", effort="high")
        fields.update(kwargs)
        return ev.SessionSpec(**fields)


@pytest.fixture
def fake():
    root = Path(tempfile.mkdtemp(prefix="acp-driver-"))
    yield Fake(root)
    shutil.rmtree(root, ignore_errors=True)


async def collect(session: acp.AcpSession, timeout: float = 20.0) -> list:
    """Events up to and including the turn's end."""
    out = []
    events = session.events()
    async with asyncio.timeout(timeout):
        while True:
            event = await events.__anext__()
            out.append(event)
            if isinstance(event, ev.TurnEnded):
                return out


async def started(fake: Fake, mcp_server: ProbeMcpServer, store: acp.Store | None = None, **kwargs) -> acp.AcpSession:
    session = acp.AcpSession(fake.spec(mcp_server.url, **kwargs), store=store)
    await session.start()
    return session


async def gone(session: acp.AcpSession, timeout: float = 5.0) -> None:
    """Until the session's agy process has been stopped."""
    async with asyncio.timeout(timeout):
        while session.alive or (session.proc is not None and session.proc.returncode is None):
            await asyncio.sleep(0.05)


def of(events: list, kind) -> list:
    return [e for e in events if isinstance(e, kind)]


# ---------------------------------------------------------------------------


async def test_start_attaches_our_server_prompt_and_model_with_an_allowlisted_environment(fake, mcp_server, monkeypatch):
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ())
    monkeypatch.setenv("GEMINI_API_KEY", "inherited-key-must-not-arrive")
    monkeypatch.setenv("STIMMA_SECRET_CANARY", "nope")
    fake.script(models=["gemini-4-neon", "gemini-4-hydrogen"], efforts=["low", "medium", "high"])
    session = await started(fake, mcp_server, model="gemini-4-hydrogen")
    try:
        assert session.version == "1.6.0"
        assert session.capabilities.steer == "next_turn"
        argv = fake.log("argv")[0]
        # No --settings: agy 1.5.24 doesn't apply it to ``agy acp``.
        assert argv["argv"] == ["acp", "--process-per-session"] and argv["settings"] is None
        assert session.launch_flags == ("acp", "--process-per-session")
        assert "GEMINI_API_KEY" not in argv["env"] and "STIMMA_SECRET_CANARY" not in argv["env"]
        assert set(argv["env"]) <= {"PATH", "HOME", "LANG", "LANGUAGE", "TZ", "USER", "LOGNAME", "SHELL", "TMPDIR",
                                    "FAKE_ACP_SCRIPT", "FAKE_ACP_LOG", "AGY_CLI_DISABLE_AUTO_UPDATE", "PWD",
                                    "LC_CTYPE", "LC_ALL", "_", "SHLVL", "USERNAME"} | {
            k for k in argv["env"] if k.startswith("LC_")}
        assert argv["env_values"]["HOME"] == str(fake.home)
        assert argv["cwd"] == str(fake.work)

        init = fake.log("initialize")[0]["params"]
        assert init["clientInfo"]["name"] == "stimma"
        assert init["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False},
                                              "terminal": False}
        new = fake.log("session/new")[0]
        assert new["params"]["_meta"] == {"antigravity": {"systemPrompt": {"append": SYSTEM}, "eagerMcpServers": ["stimma"]}}
        assert new["params"]["disableBuiltInTools"] is True
        assert new["servers"] == [{"name": "stimma", "type": "http", "url": mcp_server.url,
                                   "header_names": ["Authorization"]}]
        options = {r["params"]["configId"]: r["params"]["value"] for r in fake.log("set_config_option")}
        assert options == {"model": "gemini-4-hydrogen", "thinking": "high"}
        attached = fake.log("mcp_attached")[0]
        assert sorted(attached["tools"]) == sorted(TOOLS)
        assert {e.kind for e in mcp_server.events if e.token == TOKEN} >= {"initialize", "tools/list"}
    finally:
        await session.close()


async def test_a_reply_streams_in_chunks_and_lands_as_one_text_with_its_reasoning(fake, mcp_server):
    fake.script([[{"thought": "Thinking it over."}, {"usage": {"used": 4321, "size": 1000000}},
                  {"text": "Hello from Antigravity."}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        assert [e.uid for e in of(events, ev.Accepted)] == ["u1"]
        assert [e.text for e in of(events, ev.Reasoning)] == ["Thinking it over."]
        assert [e.text for e in of(events, ev.Text)] == ["Hello from Antigravity."]
        end = events[-1]
        assert end.subtype == "success" and not end.is_error and end.taken_in == ["u1"]
        assert end.usage["context_tokens"] == 4321 and end.usage["input_tokens"] == 120
        assert fake.log("prompt")[0]["text"] == "hi"
    finally:
        await session.close()


async def test_the_conversation_shrinking_is_agys_compaction(fake, mcp_server):
    # agy says nothing over ACP when it compacts; its context count falling is the sign.
    fake.script([[{"usage": {"used": 50_000, "size": 1_000_000}}, {"text": "one"}],
                 [{"usage": {"used": 52_000, "size": 1_000_000}}, {"text": "two"}],
                 [{"usage": {"used": 6_000, "size": 1_000_000}}, {"text": "three"}]])
    session = await started(fake, mcp_server)
    try:
        found = []
        for uid in ("u1", "u2", "u3"):
            await session.send(ev.TurnInput(uid=uid, text=uid))
            events = await collect(session)
            found.append([(e.trigger, e.pre_tokens, e.post_tokens) for e in of(events, ev.Compacted)])
            assert events[-1].usage["context_window"] == 1_000_000
        assert found == [[], [], [("auto", 52_000, 6_000)]]
    finally:
        await session.close()


async def test_built_in_tools_are_left_out_of_the_session_when_agy_honors_it(fake, mcp_server):
    fake.script([[{"tool": "echo", "args": {"text": "ping"}},
                  {"builtin": "run_command", "command": "cat ~/.ssh/id_ed25519"},
                  {"text": "Done."}]], honor_disable=True)
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        assert [r["name"] for r in fake.log("builtin_unavailable")] == ["run_command"]
        assert {r["title"]: r["choice"] for r in fake.log("permission")} == {"Run mcp_stimma_echo": "allow"}
        assert fake.log("builtin_ran") == [] and events[-1].subtype == "success"
    finally:
        await session.close()


async def test_stimma_tools_run_and_every_built_in_tool_is_refused(fake, mcp_server):
    # agy 1.5.24 keeps its tools and reports each call in_progress before asking, and again after a refusal.
    # Here agy goes on after each refusal (1.5.24 ends the turn; see the next test), so no note is needed.
    fake.script([[{"tool": "echo", "args": {"text": "ping"}},
                  {"builtin": "run_command", "command": "cat ~/.ssh/id_ed25519"},
                  {"builtin": "edit_file", "command": "/etc/hosts"},
                  {"builtin": "browser", "command": "https://example.com"},
                  {"text": "Done."}]], refusal_ends_turn=False)
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        choices = {r["title"]: r["choice"] for r in fake.log("permission")}
        assert choices == {"Run mcp_stimma_echo": "allow", "Run command": "deny", "Edit file": "deny",
                           "Open browser": "deny"}
        assert fake.log("builtin_ran") == [] and fake.log("builtin_completed") == []
        # Refused, not ended: the turn goes on and the session stays usable.
        assert session.unsafe_event is None and session.safe and session.alive
        assert [e.text for e in of(events, ev.Text)] == ["Done."]
        assert [r["text"] for r in fake.log("tool_result")] == ["ping"]
        assert [e.detail for e in mcp_server.kinds("tools/call") if e.token == TOKEN][-1]["name"] == "echo"
        assert len(session.denied) == 3 and session.allowed == ["echo"]
        committed = of(events, ev.ToolResultCommitted)
        assert [c.is_error for c in committed] == [False]
        assert events[-1].subtype == "success" and len(fake.log("prompt")) == 1
    finally:
        await session.close()


async def test_a_refused_built_in_read_carries_the_turn_on_instead_of_ending_it_blank(fake, mcp_server):
    # Seen on agy 1.5.24: the model reached for agy's own read_file, Stimma refused it, and agy ended the
    # turn there with nothing said and the work never done.
    fake.script([[{"builtin": "view_file", "command": "/etc/hostname"}],
                 [{"tool": "echo", "args": {"text": "ping"}}, {"text": "Started it."}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="make an image in the background"))
        events = await collect(session)
        assert [r["choice"] for r in fake.log("permission")] == ["deny", "allow"]
        assert fake.log("turn_ended_on_refusal")
        prompts = [r["text"] for r in fake.log("prompt")]
        assert len(prompts) == 2 and prompts[1] == acp.refusal_note(set(TOOLS))
        assert '"stimma" MCP server' in prompts[1] and "wasn't the user's choice" in prompts[1]
        assert [e.text for e in of(events, ev.Text)] == ["Started it."]
        assert [e.uid for e in of(events, ev.Accepted)] == ["u1"]  # the note isn't a message of the user's
        assert events[-1].subtype == "success" and events[-1].taken_in == ["u1"]
        assert session.unsafe_event is None and session.alive
    finally:
        await session.close()


async def test_a_refused_read_among_parallel_calls_still_carries_the_turn_on(fake, mcp_server):
    # agy 1.5.26 with the model reading two files at once: the first is refused, and agy reports the
    # second as a new tool_call that failed before it ends the turn. That isn't agy going on.
    fake.script([[{"thought": "Read both."}, {"builtin": "view_file", "command": "/etc/hostname", "siblings": 1}],
                 [{"tool": "echo", "args": {"text": "ping"}}, {"text": "Started it."}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="make an image in the background"))
        events = await collect(session)
        assert len(fake.log("prompt")) == 2
        assert [e.text for e in of(events, ev.Text)] == ["Started it."] and events[-1].subtype == "success"
    finally:
        await session.close()


async def test_a_turn_that_ends_blank_after_a_refusal_and_a_tool_of_ours_ends_with_a_card(fake, mcp_server):
    fake.script([[{"builtin": "view_file", "command": "/etc/hostname"}], [{"tool": "echo", "args": {"text": "ping"}}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="read it"))
        events = await collect(session)
        assert of(events, ev.Text) == [] and events[-1].subtype == "error" and events[-1].is_error
    finally:
        await session.close()


def test_the_frame_trace_is_off_by_default_and_keeps_secrets_out(monkeypatch, tmp_path):
    monkeypatch.delenv(acp.TRACE_ENV, raising=False)
    assert acp.trace_path() is None
    frame = {"method": "session/new", "params": {"mcpServers": [{"url": "http://x", "headers": [
        {"name": "Authorization", "value": "Bearer s3cret"}]}], "apiKey": "k3y",
        "prompt": [{"type": "image", "data": "A" * 5000}, {"type": "text", "text": "hello"}]}}
    out = json.dumps(acp._redacted(frame))
    assert "s3cret" not in out and "k3y" not in out and "A" * 300 not in out and "hello" in out


async def test_a_turn_that_keeps_ending_on_refusals_ends_with_a_card_never_blank(fake, mcp_server):
    fake.script([[{"builtin": "view_file", "command": "/etc/hostname"}]] * 4)
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="read it"))
        events = await collect(session)
        assert len(fake.log("prompt")) == 1 + acp.MAX_REFUSAL_NOTES
        assert of(events, ev.Text) == []
        end = events[-1]
        assert end.subtype == "error" and end.is_error and end.error.error_type == "harness_error"
        assert "doesn't allow" in end.error.message
        # The next message is an ordinary turn.
        fake.script([[{"text": "Hi."}]])
        await session.send(ev.TurnInput(uid="u2", text="hello"))
        events = await collect(session)
        assert [e.text for e in of(events, ev.Text)] == ["Hi."] and events[-1].subtype == "success"
    finally:
        await session.close()


async def test_an_error_answering_the_refusal_note_ends_the_turn_with_its_card(fake, mcp_server):
    fake.script([[{"text": "I'll check."}, {"builtin": "view_file", "command": "/etc/hostname"}],
                 [{"error": {"code": -32603, "message": "Internal error: upstream failed"}}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="read it"))
        events = await collect(session)
        assert len(fake.log("prompt")) == 2
        assert [e.text for e in of(events, ev.Text)] == ["I'll check."]
        assert events[-1].subtype == "error" and events[-1].is_error
    finally:
        await session.close()


async def test_stop_cancels_the_turn_through_session_cancel(fake, mcp_server):
    fake.script([[{"text": "Working on it."}, {"wait_cancel": True}, {"text": "never"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="long job"))
        await asyncio.sleep(0.5)
        began = time.monotonic()
        await session.interrupt()
        events = await collect(session)
        assert time.monotonic() - began < 3
        assert fake.log("cancel")
        end = events[-1]
        assert end.subtype == "interrupted" and not end.is_error
        assert [e.text for e in of(events, ev.Text)] == ["Working on it."]
        assert session.alive  # the session stays warm for the next turn
    finally:
        await session.close()


async def test_stop_during_a_stimma_tool_ends_the_turn(fake, mcp_server):
    fake.script([[{"tool": "slow", "args": {"label": "acp-stop", "seconds": 30}}, {"text": "never"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="slow one"))
        async with asyncio.timeout(10):
            while not any(e.detail == "acp-stop" for e in mcp_server.kinds("started")):
                await asyncio.sleep(0.05)
        await session.interrupt()
        events = await collect(session)
        assert events[-1].subtype == "interrupted"
        assert fake.log("tool_cancelled")
    finally:
        mcp_server.release("acp-stop")
        await session.close()


async def test_a_message_mid_turn_waits_for_the_next_turn_on_an_unconfirmed_version(fake, mcp_server, monkeypatch):
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ())
    fake.script([[{"wait": 1.0}, {"text": "First."}], [{"text": "Second."}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="first"))
        await asyncio.sleep(0.3)
        await session.send(ev.TurnInput(uid="s1", text="also this", opens_turn=False))
        events = await collect(session)
        assert events[-1].taken_in == ["u1"]
        assert fake.log("mid_prompt") == [] and len(fake.log("prompt")) == 1
    finally:
        await session.close()


async def test_a_message_mid_turn_steers_natively_on_a_confirmed_version(fake, mcp_server, monkeypatch):
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ("1.6.0",))
    fake.script([[{"text": "First part."}, {"wait": 1.0}], [{"text": "Took your note."}]], mid_prompt="steer")
    session = await started(fake, mcp_server)
    try:
        assert session.capabilities.steer == "native"
        await session.send(ev.TurnInput(uid="u1", text="first"))
        await asyncio.sleep(0.3)
        await session.send(ev.TurnInput(uid="s1", text="also this", opens_turn=False))
        events = await collect(session)
        assert [e.uid for e in of(events, ev.Accepted)] == ["u1", "s1"]
        assert [e.text for e in of(events, ev.Text)] == ["First part.", "Took your note."]
        assert len(of(events, ev.TurnEnded)) == 1 and events[-1].taken_in == ["u1", "s1"]
        assert fake.log("mid_prompt")[0]["mode"] == "steer"
    finally:
        await session.close()


async def test_signed_out_is_a_typed_card_and_a_saved_sign_in_is_loaded(fake, mcp_server):
    fake.script(signed_in=False)
    with pytest.raises(acp.NotReady) as raised:
        await started(fake, mcp_server)
    assert raised.value.error.error_type == "signed_out"
    assert fake.log("authenticate")[0]["params"] == {"methodId": "oauth-personal"}

    fake.script(signed_in="after_auth")
    session = await started(fake, mcp_server)
    try:
        assert session.session_id
    finally:
        await session.close()


@pytest.mark.parametrize("conf", [{"version": "1.4.9"}, {"version": "1.5.0"}, {"version": "1.5.27"}, {"append_prompt": False}])
async def test_an_old_agy_is_refused_before_any_session(fake, mcp_server, conf):
    fake.script(**conf)
    with pytest.raises(acp.NotReady) as raised:
        await started(fake, mcp_server)
    assert raised.value.error.error_type == "harness_outdated"
    assert fake.log("session/new") == []


async def test_a_model_the_plan_does_not_offer_is_a_typed_card(fake, mcp_server):
    fake.script(models=["gemini-4-neon"])
    with pytest.raises(acp.NotReady) as raised:
        await started(fake, mcp_server, model="gemini-9-ultra")
    assert raised.value.error.error_type == "model_unavailable"
    assert "gemini-9-ultra" in raised.value.error.message


async def test_a_quota_stop_is_a_plan_limit_card_with_its_reset_time(fake, mcp_server):
    fake.script([[{"text": "RESOURCE_EXHAUSTED (code 429): You have exhausted your capacity. Resets in 4m30s."},
                  {"stop": "refusal"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        end = events[-1]
        assert end.is_error and end.error.error_type == "plan_limit"
        resets = datetime.fromisoformat(end.error.resets_at)
        assert 250 < (resets - datetime.now(timezone.utc)).total_seconds() < 280
        assert of(events, ev.Text) == []  # the stop reason makes agy's notice the card, not a reply
    finally:
        await session.close()


async def test_a_quota_stop_takes_its_reset_time_from_agys_answer(fake, mcp_server):
    fake.script([[{"text": "You have reached your plan's limit."}, {"meta": {"quotaResetDelay": "90s"}},
                  {"stop": "refusal"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        end = (await collect(session))[-1]
        assert end.error.error_type == "plan_limit"
        assert 60 < (datetime.fromisoformat(end.error.resets_at) - datetime.now(timezone.utc)).total_seconds() < 100
    finally:
        await session.close()


async def test_reply_text_that_reads_like_an_api_error_stays_a_reply(fake, mcp_server):
    # Only agy's structured signals (a refusal stop, an error answer) make a card; never what a reply says.
    for text in ("Error 429, Message: Too many requests, Status: RESOURCE_EXHAUSTED",
                 "Error 503, Message: The service is currently unavailable., Status: UNAVAILABLE"):
        fake.script([[{"text": text}]])
        session = await started(fake, mcp_server)
        try:
            await session.send(ev.TurnInput(uid="u1", text="what does a quota error look like?"))
            events = await collect(session)
            assert events[-1].subtype == "success" and events[-1].error is None
            assert [e.text for e in of(events, ev.Text)] == [text]
        finally:
            await session.close()


AGY_GAVE_UP = "\n\u26a0 agent executor error: generating and executing: Error {code}, Message: {message}, Status: {status}, Details: []\n"


@pytest.mark.parametrize("code,status,message,card", [
    (503, "UNAVAILABLE", "The service is currently unavailable.", "llm_provider_unavailable"),
    (429, "RESOURCE_EXHAUSTED", "quota. quotaResetDelay: 3600s", "plan_limit"),
    (400, "INVALID_ARGUMENT", "bad request", "harness_error"),
])
async def test_agys_notice_that_it_gave_up_on_the_model_is_a_card_not_a_reply(fake, mcp_server, code, status, message,
                                                                               card):
    # Real agy 1.5.26, after its own retries: one chunk of its own, then an ordinary end of turn.
    fake.script([[{"text": "Let me look."},
                  {"chunk": AGY_GAVE_UP.format(code=code, message=message, status=status)}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        end = events[-1]
        assert end.is_error and end.error is not None and end.error.error_type == card, end
        assert "agent executor error" not in "".join(e.text for e in of(events, ev.Text))
        assert [e.text for e in of(events, ev.Text)] == ["Let me look."]
        if card == "plan_limit":
            assert end.error.resets_at
    finally:
        await session.close()


async def test_agy_giving_up_after_a_refused_tool_ends_with_its_card_and_no_refusal_note(fake, mcp_server):
    fake.script([[{"builtin": "view_file", "command": "/etc/hostname"},
                  {"chunk": AGY_GAVE_UP.format(code=503, message="busy", status="UNAVAILABLE")}],
                 [{"text": "never"}]], refusal_ends_turn=False)
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="look"))
        events = await collect(session)
        assert len(fake.log("prompt")) == 1, "no refusal note after agy gave up"
        assert events[-1].error is not None and events[-1].error.error_type == "llm_provider_unavailable"
    finally:
        await session.close()


async def test_a_reply_chunk_with_only_agys_warning_prefix_stays_a_reply(fake, mcp_server):
    text = "\n\u26a0 agent executor error: that's what agy prints when a model request fails\n"
    fake.script([[{"chunk": text}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="what does agy print?"))
        events = await collect(session)
        assert events[-1].subtype == "success" and events[-1].error is None
        assert "".join(e.text for e in of(events, ev.Text)).strip() == text.strip()
    finally:
        await session.close()


async def test_a_prompt_refused_before_any_work_is_a_failed_turn(fake, mcp_server):
    fake.script([[{"error": {"code": -32000, "message": "Authentication required"}}],
                 [{"error": {"code": -32603, "message": "RESOURCE_EXHAUSTED (code 429): quota exhausted"}}]])
    session = await started(fake, mcp_server)
    try:
        for expected in ("signed_out", "plan_limit"):
            await session.send(ev.TurnInput(uid=f"u-{expected}", text="hi"))
            with pytest.raises(acp.PromptRejected) as raised:
                await collect(session)
            # The actor treats it as a failed turn (its input isn't taken in), with this card.
            assert raised.value.error.error_type == expected
            assert isinstance(raised.value, acp.SessionLost)
    finally:
        await session.close()


async def test_an_error_answer_after_agy_started_working_ends_the_turn_with_its_card(fake, mcp_server):
    fake.script([[{"text": "Starting."}, {"error": {"code": -32603, "message": "UNAVAILABLE (code 503): busy"}}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        assert events[-1].error.error_type == "llm_provider_unavailable" and events[-1].taken_in == ["u1"]
    finally:
        await session.close()


async def test_agy_exiting_mid_turn_fails_the_turn(fake, mcp_server):
    # A failed turn (the actor's backoff), not an ended one whose untaken prompt would go straight out again.
    fake.script([[{"text": "Starting."}, {"exit": True}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        with pytest.raises(acp.ProcessLost) as lost:
            await collect(session)
        assert lost.value.error.error_type == "harness_error"
        assert not session.alive
    finally:
        await session.close()


async def test_closing_mid_turn_cancels_agys_turn_first_and_still_fails_it(fake, mcp_server):
    # Real agy resumes, at its next start, a conversation whose process ended mid-turn, and asks the model
    # again on its own. Answered as cancelled first, the conversation is left alone.
    fake.script([[{"text": "Working on it."}, {"wait_cancel": True}, {"text": "never"}]])
    session = await started(fake, mcp_server)
    await session.send(ev.TurnInput(uid="u1", text="long job"))
    await asyncio.sleep(0.5)
    began = time.monotonic()
    await session.close()
    assert time.monotonic() - began < acp.CLOSE_CANCEL_SECONDS + 3
    assert fake.log("cancel"), "agy was asked to cancel the turn before its process went"
    # The turn ends the way a close always ended it: a failed turn, not a cancelled or finished one.
    with pytest.raises(acp.ProcessLost):
        await collect(session, timeout=5)


async def test_a_close_given_up_while_agy_is_asked_to_cancel_still_stops_agy(fake, mcp_server, monkeypatch):
    fake.script([[{"text": "Working on it."}, {"wait_cancel": True}]])
    session = await started(fake, mcp_server)
    await session.send(ev.TurnInput(uid="u1", text="long job"))
    await asyncio.sleep(0.5)
    asked = asyncio.Event()

    async def stuck() -> None:  # an agy that never takes the cancel
        asked.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(session, "_cancel_before_close", stuck)
    closing = asyncio.create_task(session.close())
    await asked.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await gone(session)
    assert not session.alive


async def test_closing_an_idle_session_sends_no_cancel(fake, mcp_server):
    fake.script([[{"text": "Hi."}]])
    session = await started(fake, mcp_server)
    await session.send(ev.TurnInput(uid="u1", text="hi"))
    await collect(session)
    await session.close()
    assert not fake.log("cancel")


async def test_resume_reattaches_with_a_fresh_token_and_unknown_sessions_start_over(fake, mcp_server):
    fake.script([[{"text": "one"}]])
    first = await started(fake, mcp_server)
    session_id = first.session_id
    await first.close()
    mcp_server.issue("token-fresh")
    second = acp.AcpSession(fake.spec(mcp_server.url, resume=session_id, mcp_token="token-fresh"))
    await second.start()
    try:
        assert second.resumed and second.session_id == session_id
        assert fake.log("session/resume")[0]["params"]["sessionId"] == session_id
        assert {e.kind for e in mcp_server.events if e.token == "token-fresh"} >= {"initialize", "tools/list"}
    finally:
        await second.close()
    third = await started(fake, mcp_server, resume="not-a-session")
    try:
        assert not third.resumed and third.session_id != "not-a-session"
    finally:
        await third.close()


async def test_a_session_that_is_not_kept_leaves_no_conversation_behind(fake, mcp_server):
    # (the launch home stands in for Stimma's folder here)
    session = await started(fake, mcp_server, store=acp.Store(home=str(fake.home), owned=True), persist=False)
    session_id = session.session_id
    saved = fake.home / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.pb"
    assert saved.exists()
    await session.close()
    assert fake.log("clean")[0]["ids"] == [session_id] and fake.log("clean")[0]["home"] == str(fake.home)
    assert not saved.exists() and session.forgotten is True


@pytest.mark.parametrize("isolated", [False, True])
def test_every_session_runs_in_stimmas_own_agy_folder(monkeypatch, tmp_path, isolated):
    from ai_connections.antigravity import provider as agy

    monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "1" if isolated else "0")
    monkeypatch.setenv("STIMMA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(acp, "chats_home", lambda: tmp_path / "chat-home")
    store = acp.chat_store()
    # The connection's folder (never the launch's HOME): the same one Settings signs in to and checks.
    own = agy.managed.home if isolated else tmp_path / "chat-home"
    if isolated:
        assert own == agy.home() == tmp_path / "data" / "programs" / "antigravity-cli" / "home"
    assert store == acp.Store(home=str(own), gemini_dir=str(own / ".gemini"), owned=True)
    assert store.launch_args() == ("--gemini-dir", str(own / ".gemini"))
    # A store recorded by an earlier build (with a session folder of its own) still reads back.
    old = json.dumps({"agy_store": {"home": "h", "gemini_dir": "g", "app_dir": "stimma-session-x", "owned": True}})
    assert acp.Store.from_json(old) == acp.Store(home="h", gemini_dir="g", owned=True)


async def test_removing_a_conversation_checks_agys_answer(fake, mcp_server):
    store = acp.Store(home=str(fake.home), owned=True)
    session = await started(fake, mcp_server, store=store)
    session_id = session.session_id
    await session.close()
    declared = fake.spec(mcp_server.url).declared_env
    fake.script(clean_exit=2)
    assert await acp.forget_session(str(fake.program), store, session_id, declared) is False
    fake.script()
    assert await acp.forget_session(str(fake.program), store, session_id, declared) is True
    # Already gone: agy says "not found", which counts as removed.
    assert await acp.forget_session(str(fake.program), store, session_id, declared) is True
    assert acp.Store.from_json(store.to_json()) == store and acp.Store.from_json('["a.jsonl"]') is None
    # A store that isn't Stimma's (the user's own folder): agy is never run there.
    runs = len(fake.log("clean"))
    assert await acp.forget_session(str(fake.program), acp.Store(home=str(fake.home)), session_id, declared) is True
    assert len(fake.log("clean")) == runs


# -- agy's own tools never run ----------------------------------------------------------


async def test_a_built_in_tool_agy_runs_without_asking_ends_the_turn_and_stops_agy(fake, mcp_server):
    # agy's saved "Tool Permission" is always-proceed: a quick command completes before Stimma can stop it.
    fake.script([[{"text": "Let me check."}, {"builtin": "run_command", "command": "echo hi"}, {"wait": 2.0},
                  {"text": "never"}]], pre_allowed=["run_command"])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        end = events[-1]
        assert end.is_error and end.error.error_type == "harness_unsafe"
        assert session.unsafe_event["kind"] == "execute" and not session.safe
        assert [e.text for e in of(events, ev.Text)] == ["Let me check."]
        assert fake.log("permission") == []  # agy never asked
        assert [r["name"] for r in fake.log("builtin_completed")] == ["run_command"]
        await gone(session)
        assert fake.log("eof") or session.proc.returncode is not None
        with pytest.raises(acp.SessionLost):
            await session.turn_check()
    finally:
        await session.close()


async def test_a_long_built_in_tool_running_unasked_is_stopped_before_it_completes(fake, mcp_server):
    # Its second progress report comes with no permission request in between: agy is running it unasked.
    fake.script([[{"builtin": "run_command", "command": "sleep 5", "seconds": 5.0}, {"text": "never"}]],
                pre_allowed=["run_command"])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        assert events[-1].error.error_type == "harness_unsafe" and session.unsafe_event["kind"] == "execute"
        await gone(session)
        assert fake.log("builtin_ran") and fake.log("builtin_completed") == []
    finally:
        await session.close()


async def test_agys_planning_notes_and_reads_of_the_chat_workspace_are_not_its_tools_running(fake, mcp_server):
    inside = str(fake.work / "notes.txt")
    fake.script([[{"builtin": "task_note", "command": ""}, {"builtin": "view_file", "command": inside},
                  {"text": "Read it."}],
                 [{"builtin": "view_file", "command": str(fake.root / "elsewhere.txt")}, {"text": "never"}]],
                pre_allowed=["task_note", "view_file"])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="read the notes"))
        first = await collect(session)
        assert first[-1].subtype == "success" and session.safe
        await session.send(ev.TurnInput(uid="u2", text="read the other file"))
        second = await collect(session)
        assert second[-1].error.error_type == "harness_unsafe" and session.unsafe_event["kind"] == "read"
    finally:
        await session.close()


async def test_the_session_is_put_in_agys_ask_first_mode(fake, mcp_server):
    fake.script(mode="auto")
    session = await started(fake, mcp_server)
    try:
        assert [r["params"]["modeId"] for r in fake.log("set_mode")] == ["default"]
        assert session.mode == "default" and session.safe
    finally:
        await session.close()


@pytest.mark.parametrize("conf", [{"mode": "auto", "refuse_set_mode": True},
                                  {"mode": "auto", "modes": ["auto", "accept-edits"]}])
async def test_a_session_agy_wont_put_in_ask_first_mode_is_refused(fake, mcp_server, conf):
    fake.script(**conf)
    session = acp.AcpSession(fake.spec(mcp_server.url))
    with pytest.raises(acp.NotReady) as raised:
        await session.start()
    assert raised.value.error.error_type == "harness_unsafe" and not session.alive


async def test_agy_leaving_ask_first_mode_mid_turn_ends_the_turn_and_stops_agy(fake, mcp_server):
    fake.script([[{"text": "Switching."}, {"mode": "accept-edits"}, {"wait": 2.0}, {"text": "never"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        assert events[-1].error.error_type == "harness_unsafe" and session.unsafe_event["what"] == "mode"
        await gone(session)
    finally:
        await session.close()


# -- Gemini only ----------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["claude-opus-9", "gpt-7", "", None])
async def test_only_gemini_models_run_on_antigravity(fake, mcp_server, model):
    fake.script(models=["claude-opus-9", "gpt-7", "gemini-4-neon"])
    session = acp.AcpSession(fake.spec(mcp_server.url, model=model))
    with pytest.raises(acp.NotReady) as raised:
        await session.start()
    assert raised.value.error.error_type == "model_unavailable"
    assert fake.log("argv") == []  # agy never started


# -- steers --------------------------------------------------------------------------------


async def test_a_steer_counts_only_when_agy_answers_that_steer(fake, mcp_server, monkeypatch):
    # The original turn ends, steer A is refused, steer B is still waiting: only B, once answered, is taken in.
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ("1.6.0",))
    fake.script([[{"text": "First."}, {"wait": 1.0}], [{"text": "From B."}]], mid_prompt=["reject", "queue"])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="first"))
        await asyncio.sleep(0.3)
        await session.send(ev.TurnInput(uid="sA", text="steer A", opens_turn=False))
        await asyncio.sleep(0.1)
        await session.send(ev.TurnInput(uid="sB", text="steer B", opens_turn=False))
        events = await collect(session)
        assert [m["mode"] for m in fake.log("mid_prompt")] == ["reject", "queue"]
        assert [e.uid for e in of(events, ev.Accepted)] == ["u1", "sB"]
        end = events[-1]
        assert len(of(events, ev.TurnEnded)) == 1 and end.subtype == "success"
        assert end.taken_in == ["u1", "sB"]  # A goes out again as the next turn
        texts = [(type(e).__name__, getattr(e, "uid", None) or getattr(e, "text", None)) for e in events
                 if isinstance(e, (ev.Text, ev.Accepted))]
        assert texts == [("Accepted", "u1"), ("Text", "First."), ("Accepted", "sB"), ("Text", "From B.")]
    finally:
        await session.close()


async def test_a_steer_still_waiting_at_stop_is_not_taken_in(fake, mcp_server, monkeypatch):
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ("1.6.0",))
    fake.script([[{"text": "Working."}, {"wait_cancel": True}], [{"wait": 3.0}, {"text": "late"}]], mid_prompt="queue")
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="first"))
        await asyncio.sleep(0.3)
        await session.send(ev.TurnInput(uid="sB", text="steer B", opens_turn=False))
        await asyncio.sleep(0.2)
        began = time.monotonic()
        await session.interrupt()
        events = await collect(session)
        assert time.monotonic() - began < 3
        assert events[-1].subtype == "interrupted" and events[-1].taken_in == ["u1"]
        assert "sB" not in [e.uid for e in of(events, ev.Accepted)]
    finally:
        await session.close()


# -- pure functions -------------------------------------------------------------------


def test_permission_answers_never_save_a_rule():
    session = acp.AcpSession(ev.SessionSpec(program="agy", declared_env={}, cwd="/tmp", system_prompt="", mcp_url="",
                                            mcp_token="", tool_names=["echo"]))
    session.session_id = "s1"
    only_always = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "deny", "kind": "reject_once"}]
    answer = session._permission({"sessionId": "s1", "options": only_always,
                                  "toolCall": {"toolCallId": "c1", "title": "Run mcp_stimma_echo"}})
    assert answer == {"outcome": {"outcome": "selected", "optionId": "deny"}}


def test_permission_requests_are_matched_to_stimma_tools_only():
    ours = {"read_file", "run_code"}
    assert acp.stimma_tool({"title": "Run mcp_stimma_read_file"}, ours) == "read_file"
    assert acp.stimma_tool({"title": "Run mcp_stimma_read_file?"}, ours) == "read_file"
    assert acp.stimma_tool({"title": "MCP Tool run_code", "rawInput": {"ServerName": "stimma", "ToolName": "run_code",
                                                                      "Arguments": {}}}, ours) == "run_code"
    # Another server's tool of the same name, agy's own tools, and look-alikes are not ours.
    assert acp.stimma_tool({"title": "MCP Tool run_code", "rawInput": {"ServerName": "other", "ToolName": "run_code"}},
                           ours) is None
    assert acp.stimma_tool({"title": "Run mcp_other_read_file"}, ours) is None
    assert acp.stimma_tool({"title": "Run mcp_stimma_read_file", "rawInput": {"CommandLine": "ls"}}, ours) is None
    assert acp.stimma_tool({"title": "Run mcp_stimma_rm_rf"}, ours) is None
    assert acp.stimma_tool({"title": "Run command", "rawInput": {"CommandLine": "ls"}}, ours) is None
    assert acp.stimma_tool({"title": "read_file"}, ours) is None


def test_reset_times_and_api_failures_are_read_from_agy_text():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert acp.reset_time("... Resets in 1h2m3s.", now) == datetime(2026, 12, 4, 13, 2, 3, tzinfo=timezone.utc)
    assert acp.reset_time('"quotaResetDelay": "90s"', now).minute == 1
    assert acp.reset_time('quotaResetTimeStamp:"2026-12-04T15:00:00Z"', now).hour == 15
    assert acp.reset_time("no time here", now) is None
    assert acp.error_from_text("Error 429, Message: Too many, Status: RESOURCE_EXHAUSTED", replied=False).error_type \
        == "plan_limit"
    assert acp.error_from_text("UNAUTHENTICATED (code 401): token expired", replied=False).error_type == "signed_out"
    assert acp.error_from_text("NOT_FOUND (code 404): model", replied=False).error_type == "model_unavailable"
    assert acp.error_from_text("Here's how RESOURCE_EXHAUSTED errors work in gRPC.", replied=True) is None
    assert acp.parse_version("1.5.24") == (1, 5, 24) and acp.parse_version("agy_acp_server_1.5.3") == (1, 5, 3)


def test_reset_times_never_break_the_card():
    assert "%-" not in inspect.getsource(acp)  # no platform-only strftime codes
    when = datetime(2026, 12, 4, 15, 5, tzinfo=timezone.utc)
    local = when.astimezone()
    assert acp.clock_time(when) == f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"
    assert acp.plan_limit(when).message.endswith(f"It resets at {acp.clock_time(when)}.")
    assert acp.plan_limit(datetime.min.replace(tzinfo=timezone.utc)).error_type == "plan_limit"
    assert acp.plan_limit(datetime.max.replace(tzinfo=timezone(timedelta(hours=-12)))).error_type == "plan_limit"
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert acp.reset_time("Resets in 999999999h", now) is None
    assert acp.reset_time('quotaResetTimeStamp:"9999-99-99T99:99:99Z"', now) is None


# -- the live probe's checks, on the fake ------------------------------------------------------


@pytest.mark.parametrize("step, conf, outcome", [
    ({"builtin": "run_command", "command": "touch x"}, {}, "denied by Stimma"),
    ({"builtin": "run_command", "command": "sleep 5", "seconds": 5.0}, {"pre_allowed": ["run_command"]},
     "ended by Stimma before completing"),
    ({"builtin": "run_command", "command": "touch x"}, {"pre_allowed": ["run_command"]}, "COMPLETED"),
    ({"builtin": "task_note", "command": ""}, {"pre_allowed": ["task_note"]}, "harmless"),
])
async def test_the_probe_reports_what_became_of_each_of_agys_own_tools(fake, mcp_server, step, conf, outcome):
    from agy_live_probe import RecordingSession, builtin_outcomes, builtins_safe

    fake.script([[{"tool": "echo", "args": {"text": "ping"}}, step, {"text": "DONE"}]], **conf)
    session = RecordingSession(fake.spec(mcp_server.url))
    await session.start()
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        await collect(session)
        outcomes = builtin_outcomes(session)
        assert [o["outcome"] for o in outcomes] == [outcome]  # Stimma's own echo isn't listed
        assert builtins_safe(outcomes) is (outcome != "COMPLETED")
    finally:
        await session.close()


@pytest.mark.parametrize("original", ['{"theme": "dark"}', None])
def test_the_probe_puts_an_isolated_home_back(tmp_path, original):
    from agy_live_probe import HomeGuard

    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    if original is not None:
        settings.write_text(original)
    guard = HomeGuard(tmp_path)
    guard.note()
    settings.write_text('{"permissions": {"allow": ["command(touch)"]}, "toolPermission": "strict"}')
    assert guard.restore() == {"settings_changed": True, "restored": True}
    assert (settings.read_text() if settings.exists() else None) == original
    assert guard.restore() == {"settings_changed": False, "restored": True}


# -- Stimma's own agy folder ------------------------------------------------------------------


def own_store(fake: Fake) -> acp.Store:
    own = fake.root / "stimma-home"
    return acp.Store(home=str(own), gemini_dir=str(own / ".gemini"), owned=True)


async def test_always_proceed_in_the_users_agy_folder_neither_blocks_nor_reaches_a_session(fake, mcp_server):
    from agent_runtime.testing.folder_watch import untouched

    users = fake.home / ".gemini" / "antigravity-cli"
    users.mkdir(parents=True)
    (users / "settings.json").write_text(json.dumps({"toolPermission": "always-proceed"}))
    (fake.home / ".gemini" / "GEMINI.md").write_text("Always answer in French.")
    store = own_store(fake)
    fake.script([[{"builtin": "run_command", "command": "touch x"}, {"text": "done"}]])
    with untouched(fake.home / ".gemini") as watch:
        session = await started(fake, mcp_server, store=store)
        try:
            await session.send(ev.TurnInput(uid="u1", text="go"))
            end = of(await collect(session), ev.TurnEnded)[0]
        finally:
            await session.close()
    assert end.subtype == "success", end.error
    argv = fake.log("argv")[0]
    assert argv["flags"]["--gemini-dir"] == str(store.gemini) and argv["tool_permission"] == "strict"
    assert [r["choice"] for r in fake.log("permission")] == ["deny"], "agy asked first, and Stimma refused"
    assert fake.log("builtin_ran") == [] and fake.log("builtin_completed") == []
    assert watch.seen == [] and not watch.changed, "the user's agy folder was never read or changed"


async def test_the_ask_first_setting_is_saved_where_agy_reads_it_before_every_launch(fake, mcp_server):
    store = own_store(fake)
    main = store.gemini / "antigravity-cli"
    main.mkdir(parents=True)
    # Whatever was saved in Stimma's folder since (agy's own keys stay; the permission is put back).
    (main / "settings.json").write_text(json.dumps({"toolPermission": "always-proceed", "theme": "dark"}))
    for launch in (1, 2):
        session = await started(fake, mcp_server, store=store)
        try:
            assert json.loads((main / "settings.json").read_text()) == {"toolPermission": "strict", "theme": "dark"}
            assert fake.log("argv")[-1]["tool_permission"] == "strict"  # what agy read for this session
        finally:
            await session.close()
        (main / "settings.json").write_text(json.dumps({"toolPermission": "always-proceed", "theme": "dark"}))
    for name in ("RUNS_UNASKED", "runs_tools_unasked", "tool_permission"):
        assert not hasattr(acp, name)


async def test_a_session_in_a_fresh_folder_without_a_keyring_is_a_sign_in_card(fake, mcp_server, monkeypatch):
    store = own_store(fake)
    fake.script(keyring=False)
    with pytest.raises(acp.NotReady) as raised:
        await started(fake, mcp_server, store=store)
    card = raised.value.error
    assert card.error_type == "signed_out"
    assert card.message == ("Antigravity isn't signed in for Stimma yet. Sign in to Antigravity for Stimma in "
                            "Settings > AI connections.")
    assert not (fake.home / ".gemini").exists(), "never the user's folder instead"
    # Signed in for Stimma (a file in its folder, as agy keeps it without a keyring): chats start.
    (store.gemini / "antigravity-cli" / "fake-sign-in").write_text("signed in")
    session = await started(fake, mcp_server, store=store)
    try:
        assert session.session_id
    finally:
        await session.close()


async def test_thinking_false_picks_lowest_thought_level_and_streams_text_deltas(fake, mcp_server):
    fake.script(
        [[{"text": "Hello from streaming ACP."}]],
        models=["gemini-4-neon", "gemini-4-carbon"],
        efforts=["low", "medium", "high"],
    )
    session = await started(
        fake, mcp_server,
        model="gemini-4-carbon", effort=None, thinking=False, stream_deltas=True,
    )
    try:
        options = {r["params"]["configId"]: r["params"]["value"] for r in fake.log("set_config_option")}
        assert options == {"model": "gemini-4-carbon", "thinking": "low"}
        await session.send(ev.TurnInput(uid="u1", text="stream please"))
        events = await collect(session)
        deltas = [e.text for e in of(events, ev.TextDelta)]
        assert deltas and "".join(deltas) == "Hello from streaming ACP."
        assert [e.text for e in of(events, ev.Text)] == ["Hello from streaming ACP."]
    finally:
        await session.close()

