"""The ACP driver against a scripted stand-in for ``agy acp`` and a small MCP server.

Layer 2 for Antigravity: the driver starts the fake agent as a subprocess
through the same launch path it uses for agy (allowlisted environment,
``acp --process-per-session``), the fake attaches to the probe MCP server over
HTTP with the session's bearer token, and each test scripts one or more turns.
No Antigravity account or plan is involved.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_runtime.drivers import acp
from agent_runtime.drivers import base as ev
from agent_runtime.testing.fake_acp_agent import write_launcher
from agent_runtime.testing.probe_mcp import ProbeMcpServer

pytestmark = pytest.mark.asyncio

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


async def started(fake: Fake, mcp_server: ProbeMcpServer, **kwargs) -> acp.AcpSession:
    session = acp.AcpSession(fake.spec(mcp_server.url, **kwargs))
    await session.start()
    return session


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
        assert session.version == "1.5.24"
        assert session.capabilities.steer == "next_turn"
        argv = fake.log("argv")[0]
        assert argv["argv"] == ["acp", "--process-per-session"]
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
        assert new["params"]["_meta"] == {"antigravity": {"systemPrompt": {"append": SYSTEM}}}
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


async def test_stimma_tools_run_and_every_built_in_tool_is_refused(fake, mcp_server):
    fake.script([[{"tool": "echo", "args": {"text": "ping"}},
                  {"builtin": "run_command", "command": "cat ~/.ssh/id_ed25519"},
                  {"builtin": "edit_file", "command": "/etc/hosts"},
                  {"builtin": "browser", "command": "https://example.com"},
                  {"text": "Done."}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="go"))
        events = await collect(session)
        choices = {r["title"]: r["choice"] for r in fake.log("permission")}
        assert choices == {"Run mcp_stimma_echo": "allow", "Run command": "deny", "Edit file": "deny",
                           "Open browser": "deny"}
        assert fake.log("builtin_ran") == []
        assert [r["text"] for r in fake.log("tool_result")] == ["ping"]
        assert [e.detail for e in mcp_server.kinds("tools/call") if e.token == TOKEN][-1]["name"] == "echo"
        assert len(session.denied) == 3 and session.allowed == ["echo"]
        committed = of(events, ev.ToolResultCommitted)
        assert [c.is_error for c in committed] == [False]
        assert events[-1].subtype == "success"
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
    monkeypatch.setattr(acp, "STEER_TESTED_VERSIONS", ("1.5.24",))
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


@pytest.mark.parametrize("conf", [{"version": "1.4.9"}, {"version": "1.5.0"}, {"append_prompt": False}])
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
        assert of(events, ev.Text) == []  # the error text is the card, not a reply
    finally:
        await session.close()


async def test_an_api_failure_reported_as_text_is_a_typed_card(fake, mcp_server):
    fake.script([[{"text": "Error 503, Message: The service is currently unavailable., Status: UNAVAILABLE"}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        assert events[-1].error.error_type == "llm_provider_unavailable"
        assert of(events, ev.Text) == []
    finally:
        await session.close()


async def test_a_prompt_answered_with_an_auth_error_is_signed_out(fake, mcp_server):
    fake.script([[{"error": {"code": -32000, "message": "Authentication required"}}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        assert events[-1].error.error_type == "signed_out"
    finally:
        await session.close()


async def test_agy_exiting_mid_turn_ends_the_turn_with_an_error(fake, mcp_server):
    fake.script([[{"text": "Starting."}, {"exit": True}]])
    session = await started(fake, mcp_server)
    try:
        await session.send(ev.TurnInput(uid="u1", text="hi"))
        events = await collect(session)
        assert events[-1].is_error and events[-1].error.error_type == "harness_error"
        assert not session.alive
    finally:
        await session.close()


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


async def test_a_pin_profile_session_leaves_no_conversation_behind(fake, mcp_server):
    session = await started(fake, mcp_server, persist=False)
    session_id = session.session_id
    await session.close()
    assert fake.log("clean")[0]["ids"] == [session_id]


# -- pure functions -------------------------------------------------------------------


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
