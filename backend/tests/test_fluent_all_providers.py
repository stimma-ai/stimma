"""Cross-provider Fluent runtime tests (Claude, Antigravity/ACP, pydantic_ai).

Verifies the driver, attach, ephemeral-fork, and streaming changes that make
Fluent sessions fast and reliable across all three runtime providers:
1. ClaudeSession: thinking=False env/options, CLAUDE_EFFORTS filtering,
   include_partial_messages, and StreamEvent -> ev.TextDelta translation.
2. AcpSession: _lowest_thought_level selection for both config options and
   legacy <model>-<effort> IDs when thinking=False, plus TextDelta emission.
3. Tool-free scoped parent chats skip MCP setup & handshakes on Claude and ACP.
4. forks._consume_ephemeral: accumulates multi-block ev.Text within a step,
   resets on ev.ToolUse, and falls back to TurnEnded.result.
5. forks.stream_forked_turn: streams TextDelta for Claude & Antigravity,
   preserves multi-block Text fallback without duplicating deltas, maps errors
   to TurnFailed with plan_pacing notes, propagates vendor_session_id into
   prompt_programs.session.stream_forked traces, and cleans up on early cut.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from agent_runtime import errors, forks, plan_pacing, scoped
from agent_runtime.drivers import acp, base as ev, claude as claude_driver
from prompt_programs import session as fluent_session, variants


# ---------------------------------------------------------------------------
# 1. ClaudeSession options, env, and StreamEvent -> TextDelta
# ---------------------------------------------------------------------------


def _claude_spec(**overrides) -> ev.SessionSpec:
    defaults = dict(
        program="/usr/bin/claude",
        declared_env={"HOME": "/tmp/fake-home"},
        cwd="/tmp",
        system_prompt="You are Fluent.",
        mcp_url="",
        mcp_token="",
        tool_names=[],
        model="claude-haiku-5-5",
        effort=None,
        thinking=None,
        persist=False,
        stream_deltas=False,
    )
    defaults.update(overrides)
    return ev.SessionSpec(**defaults)


def test_claude_session_thinking_false_env_and_options():
    sess = claude_driver.ClaudeSession(_claude_spec(thinking=False, effort="high", stream_deltas=True))
    env = sess._launch_env()
    assert env["CLAUDE_CODE_DISABLE_THINKING"] == "1"
    assert env["MAX_THINKING_TOKENS"] == "0"
    assert env["HOME"] == "/tmp/fake-home"
    assert json.loads(env["CLAUDE_CODE_EXTRA_BODY"]) == {"thinking": {"type": "disabled"}}
    # Does not mutate declared_env in place
    assert "CLAUDE_CODE_DISABLE_THINKING" not in sess.spec.declared_env
    assert "CLAUDE_CODE_EXTRA_BODY" not in sess.spec.declared_env

    # Merges cleanly with an existing CLAUDE_CODE_EXTRA_BODY without clobbering other keys.
    sess_merged = claude_driver.ClaudeSession(
        _claude_spec(
            thinking=False,
            declared_env={"HOME": "/tmp/fake-home", "CLAUDE_CODE_EXTRA_BODY": '{"metadata":{"k":"v"}}'},
        )
    )
    assert json.loads(sess_merged._launch_env()["CLAUDE_CODE_EXTRA_BODY"]) == {
        "metadata": {"k": "v"},
        "thinking": {"type": "disabled"},
    }

    # Sonnet 5.5, Fable, Opus, and legacy Haiku 3 must NOT receive thinking.type.disabled (400 on 5.x).
    for other_model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2", "claude-3-5-haiku-latest"):
        other = claude_driver.ClaudeSession(_claude_spec(model=other_model, thinking=False))
        assert "CLAUDE_CODE_EXTRA_BODY" not in other._launch_env()

    opts = sess.options()
    assert opts.thinking == {"type": "disabled"}
    assert opts.effort == "low"
    assert opts.include_partial_messages is True


def test_claude_session_off_effort_turns_thinking_off():
    sess = claude_driver.ClaudeSession(_claude_spec(thinking=None, effort="off"))
    env = sess._launch_env()
    assert env["CLAUDE_CODE_DISABLE_THINKING"] == "1" and env["MAX_THINKING_TOKENS"] == "0"
    opts = sess.options()
    assert opts.thinking == {"type": "disabled"}
    assert opts.effort == "low"


def test_claude_session_effort_filtering_and_default_thinking():
    sess_ok = claude_driver.ClaudeSession(_claude_spec(thinking=None, effort="high"))
    assert "CLAUDE_CODE_DISABLE_THINKING" not in sess_ok._launch_env()
    opts_ok = sess_ok.options()
    assert opts_ok.effort == "high"
    assert not getattr(opts_ok, "include_partial_messages", False)

    sess_bad = claude_driver.ClaudeSession(_claude_spec(thinking=True, effort="ultra-invalid"))
    opts_bad = sess_bad.options()
    assert opts_bad.effort is None


async def test_claude_session_events_translates_stream_event_text_deltas():
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    from claude_agent_sdk.types import StreamEvent

    fake_messages = [
        StreamEvent(
            uuid="s1",
            session_id="claude-sid-1",
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}},
            parent_tool_use_id=None,
        ),
        # Subagent stream event must be ignored
        StreamEvent(
            uuid="s2",
            session_id="claude-sid-1",
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "SUBAGENT"}},
            parent_tool_use_id="tool-parent-1",
        ),
        # Non-text delta (e.g. thinking_delta) must be ignored
        StreamEvent(
            uuid="s3",
            session_id="claude-sid-1",
            event={"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "..."}},
            parent_tool_use_id=None,
        ),
        StreamEvent(
            uuid="s4",
            session_id="claude-sid-1",
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world!"}},
            parent_tool_use_id=None,
        ),
        AssistantMessage(content=[TextBlock(text="Hello world!")], model="claude-haiku-5-5"),
        ResultMessage(
            subtype="success",
            duration_ms=10,
            duration_api_ms=10,
            is_error=False,
            num_turns=1,
            session_id="claude-sid-1",
            result="Hello world!",
        ),
    ]

    class _FakeClient:
        async def receive_messages(self):
            for msg in fake_messages:
                yield msg

    sess = claude_driver.ClaudeSession(_claude_spec(stream_deltas=True))
    sess.client = _FakeClient()

    collected = [e async for e in sess.events()]
    deltas = [e.text for e in collected if isinstance(e, ev.TextDelta)]
    texts = [e.text for e in collected if isinstance(e, ev.Text)]
    assert deltas == ["Hello ", "world!"]
    assert texts == ["Hello world!"]
    assert isinstance(collected[-1], ev.TurnEnded)
    assert collected[-1].is_error is False


# ---------------------------------------------------------------------------
# 2. AcpSession lowest thought level & TextDelta emission
# ---------------------------------------------------------------------------


def test_acp_lowest_thought_level_prefers_off_then_lowest():
    assert acp._lowest_thought_level({"options": [{"value": "high"}, {"value": "off"}, {"value": "low"}]}) == "off"
    assert acp._lowest_thought_level({"options": [{"value": "high"}, {"value": "minimal"}, {"value": "low"}]}) == "minimal"
    assert acp._lowest_thought_level({"options": [{"value": "medium"}, {"value": "low"}, {"value": "high"}]}) == "low"
    assert acp._lowest_thought_level({"options": [{"value": "custom-1"}, {"value": "custom-2"}]}) == "custom-1"
    assert acp._lowest_thought_level({"options": []}) is None


async def test_acp_choose_model_thinking_false_uses_lowest_config_and_legacy_suffix():
    spec = ev.SessionSpec(
        program="agy", declared_env={}, cwd="/tmp", system_prompt="",
        mcp_url="", mcp_token="", tool_names=[],
        model="gemini-4-carbon", effort=None, thinking=False,
    )
    sess = acp.AcpSession(spec)
    sess.session_id = "sid-1"
    calls: list[tuple[str, dict]] = []

    class _FakeClient:
        async def request(self, method: str, params: dict, timeout: float = 0.0):
            calls.append((method, params))
            if method == "session/set_config_option":
                cid, val = params["configId"], params["value"]
                updated = []
                for opt in sess.setup.get("configOptions") or []:
                    o = dict(opt)
                    if o.get("id") == cid:
                        o["currentValue"] = val
                    updated.append(o)
                return {"configOptions": updated}
            return {}

    sess.client = _FakeClient()

    # 1. Config-option variant (thought_level option present, effort=None, thinking=False)
    sess.setup = {
        "configOptions": [
            {"id": "model", "category": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}, {"value": "gemini-4-carbon"}]},
            {"id": "thinking", "category": "thought_level", "currentValue": "high", "options": [{"value": "low"}, {"value": "high"}]},
        ],
    }
    await sess._choose_model()
    assert calls == [
        ("session/set_config_option", {"sessionId": "sid-1", "configId": "model", "value": "gemini-4-carbon"}),
        ("session/set_config_option", {"sessionId": "sid-1", "configId": "thinking", "value": "low"}),
    ]

    # 2. Legacy <model>-<effort> suffix variant inside model configOption (effort=None, thinking=False)
    calls.clear()
    sess.setup = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "currentValue": "gemini-4-carbon-high",
                "options": [{"value": "gemini-4-carbon-high"}, {"value": "gemini-4-carbon-low"}],
            },
        ],
    }
    await sess._choose_model()
    assert calls == [
        ("session/set_config_option", {"sessionId": "sid-1", "configId": "model", "value": "gemini-4-carbon-low"}),
    ]


def test_acp_notification_emits_text_delta_only_when_stream_deltas_enabled():
    def _run(stream_deltas: bool) -> list:
        sess = acp.AcpSession(ev.SessionSpec(
            program="agy", declared_env={}, cwd="/tmp", system_prompt="",
            mcp_url="", mcp_token="", tool_names=[], stream_deltas=stream_deltas,
        ))
        sess.session_id = "sid-delta"
        sess._turn_open = True
        sess._notification("session/update", {
            "sessionId": "sid-delta",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "part 1"}},
        })
        sess._notification("session/update", {
            "sessionId": "sid-delta",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " part 2"}},
        })
        sess._flush_text()
        out = []
        while not sess._events.empty():
            out.append(sess._events.get_nowait())
        return out

    ev_stream = _run(True)
    assert [e.text for e in ev_stream if isinstance(e, ev.TextDelta)] == ["part 1", " part 2"]
    assert [e.text for e in ev_stream if isinstance(e, ev.Text)] == ["part 1 part 2"]

    ev_plain = _run(False)
    assert [e for e in ev_plain if isinstance(e, ev.TextDelta)] == []
    assert [e.text for e in ev_plain if isinstance(e, ev.Text)] == ["part 1 part 2"]


async def test_claude_and_acp_emit_thinking_delta_only_when_stream_deltas_enabled():
    from claude_agent_sdk.types import StreamEvent

    think_msg = StreamEvent(
        uuid="u-think",
        session_id="claude-sid-1",
        event={"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        parent_tool_use_id=None,
    )

    class _FakeClient:
        async def receive_messages(self):
            yield think_msg

    sess_on = claude_driver.ClaudeSession(_claude_spec(stream_deltas=True))
    sess_on.client = _FakeClient()
    assert [type(e) for e in [e async for e in sess_on.events()]] == [ev.ThinkingDelta]

    sess_off = claude_driver.ClaudeSession(_claude_spec(stream_deltas=False))
    sess_off.client = _FakeClient()
    assert [e async for e in sess_off.events()] == []

    # ACP agent_thought_chunk
    for enabled, expected in ((True, 1), (False, 0)):
        acp_sess = acp.AcpSession(ev.SessionSpec(
            program="agy", declared_env={}, cwd="/tmp", system_prompt="",
            mcp_url="", mcp_token="", tool_names=[], stream_deltas=enabled,
        ))
        acp_sess.session_id = "sid-think"
        acp_sess._turn_open = True
        acp_sess._notification("session/update", {
            "sessionId": "sid-think",
            "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "planning"}},
        })
        events = []
        while not acp_sess._events.empty():
            events.append(acp_sess._events.get_nowait())
        assert len([e for e in events if isinstance(e, ev.ThinkingDelta)]) == expected


async def test_variants_consume_heartbeats_keep_thinking_stream_alive(monkeypatch):
    import time
    from prompt_programs import variants

    monkeypatch.setattr(variants, "FIRST_TOKEN_SECONDS", 0.08)
    monkeypatch.setattr(variants, "STALL_SECONDS", 0.08)
    monkeypatch.setattr(variants, "TURN_SECONDS", 1.0)

    # Active thinking heartbeats ("") past FIRST_TOKEN_SECONDS should NOT fail, then deliver text.
    async def _thinking_then_text():
        for _ in range(3):
            await asyncio.sleep(0.04)
            yield ""
        yield '{"n": 1, "text": "ok"}'

    received: list[str] = []
    first = await variants._consume(_thinking_then_text(), received.append, time.monotonic())
    assert received == ['{"n": 1, "text": "ok"}']
    assert first is not None and first >= 0.1

    # A genuinely silent stream with NO heartbeats must still fail fast at FIRST_TOKEN_SECONDS.
    async def _silent():
        await asyncio.sleep(0.3)
        yield "too late"

    with pytest.raises(variants.Deadline, match="first-token deadline"):
        await variants._consume(_silent(), received.append, time.monotonic())


# ---------------------------------------------------------------------------
# 3. Tool-free scoped parent chats skip MCP setup & handshakes
# ---------------------------------------------------------------------------


class _StubDBSession:
    def __init__(self):
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None


class _StubActor:
    def __init__(self, profile_id: str, chat_id: int):
        self.profile_id = profile_id
        self.chat_id = chat_id
        self.generation = 1
        self.session = None
        self.grant = None
        self.route = None
        self.tools_lost = False
        self.session_row_id = None
        self.fingerprint = None
        self.account = None
        self.context_digest = None

    async def close(self) -> None:
        return None


async def test_tool_free_scoped_claude_attach_skips_mcp(monkeypatch, tmp_path):
    from agent_runtime import actor as actor_module, prompts, sessions, tool_calls
    from agent_runtime.mcp import endpoint as endpoint_mod, grants as grants_mod, tools as mcp_tools
    from ai_connections.claude import provider as claude_prov
    from config import get_settings

    captured_specs: list[ev.SessionSpec] = []
    endpoint_attached_called = False

    class _FakeClaudeSession:
        def __init__(self, spec: ev.SessionSpec):
            captured_specs.append(spec)
            self.spec = spec
            self.session_id = "claude-fluent-parent"
            self.version = "2.1.325"
            self.transcript_files: list[str] = []

        async def start(self):
            return None

        async def close(self):
            return None

    def _fail_if_called(*_a, **_kw):
        nonlocal endpoint_attached_called
        endpoint_attached_called = True
        return set()

    monkeypatch.setattr(claude_driver, "ClaudeSession", _FakeClaudeSession)
    monkeypatch.setattr(actor_module, "ClaudeSession", _FakeClaudeSession)
    monkeypatch.setattr(claude_prov, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/claude")))
    monkeypatch.setattr(claude_prov, "chat_env", lambda _loc, env: env)
    monkeypatch.setattr(claude_prov, "account", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(sessions, "current", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(forks, "pending", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(forks, "expire_pending", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(prompts, "system_prompt", lambda *_a, **_kw: asyncio.sleep(0, result="Fluent sys"))
    monkeypatch.setattr(tool_calls, "execution_workspace_dir", lambda _c: tmp_path)
    monkeypatch.setattr(tool_calls, "tool_scope", lambda _c: "fluent")
    monkeypatch.setattr(actor_module, "execution_workspace_dir", lambda _c: tmp_path, raising=False)
    monkeypatch.setattr(actor_module, "tool_scope", lambda _c: "fluent", raising=False)
    monkeypatch.setattr(actor_module, "chat_tool_names", lambda *_a, **_kw: [], raising=False)
    monkeypatch.setattr(mcp_tools, "chat_tool_names", lambda *_a, **_kw: [])
    monkeypatch.setattr(endpoint_mod.endpoint, "attached", _fail_if_called)
    monkeypatch.setattr(get_settings(), "llm_providers", [])

    actor = actor_module.ChatActor("default", 101)
    chat = SimpleNamespace(id=101, name="Fluent", scope_kind="fluent", scope_key="tab-1", project_id=None, flow_id=None)
    route = SimpleNamespace(kind="claude", provider_id="claude-plan", model_id="claude-haiku-5-5", model_slug="claude-plan:claude-haiku-5-5", effort=None)

    try:
        seed_needed = await actor._ensure_session(_StubDBSession(), chat, route, [])
        assert seed_needed is False
        assert len(captured_specs) == 1
        spec = captured_specs[0]
        assert spec.thinking is False
        assert spec.mcp_url == ""
        assert spec.mcp_token == ""
        assert spec.tool_names == []
        assert endpoint_attached_called is False
    finally:
        grants_mod.grants.revoke_chat("default", 101)


async def test_tool_free_scoped_acp_attach_skips_mcp(monkeypatch, tmp_path):
    from agent_runtime import prompts, sessions, tool_calls
    from agent_runtime.mcp import grants as grants_mod, tools as mcp_tools
    from ai_connections.antigravity import provider as agy_prov
    from config import get_settings

    captured_specs: list[ev.SessionSpec] = []
    tools_attached_called = False

    class _FakeAcpSession:
        def __init__(self, spec: ev.SessionSpec, **_kw):
            captured_specs.append(spec)
            self.spec = spec
            self.session_id = "acp-fluent-parent"
            self.version = "1.5.24"
            self.store = acp.Store(home=str(tmp_path), owned=True)
            self.account = None
            self.forked = False
            self.resumed = False

        async def start(self):
            return None

        async def close(self):
            return None

    async def _fail_if_called(*_a, **_kw):
        nonlocal tools_attached_called
        tools_attached_called = True
        return True

    monkeypatch.setattr(acp, "AcpSession", _FakeAcpSession)
    monkeypatch.setattr(acp, "_tools_attached", _fail_if_called)
    monkeypatch.setattr(acp, "chat_store", lambda: acp.Store(home=str(tmp_path), owned=True))
    monkeypatch.setattr(acp, "known_account", lambda *_a, **_kw: None)
    monkeypatch.setattr(agy_prov, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/agy")))
    monkeypatch.setattr(agy_prov, "chat_env", lambda _loc, env: env)
    monkeypatch.setattr(sessions, "current", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(forks, "pending", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(forks, "expire_pending", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(prompts, "system_prompt", lambda *_a, **_kw: asyncio.sleep(0, result="Fluent sys"))
    monkeypatch.setattr(tool_calls, "execution_workspace_dir", lambda _c: tmp_path)
    monkeypatch.setattr(tool_calls, "tool_scope", lambda _c: "fluent")
    monkeypatch.setattr(mcp_tools, "chat_tool_names", lambda *_a, **_kw: [])
    monkeypatch.setattr(get_settings(), "llm_providers", [])

    actor = _StubActor("default", 102)
    chat = SimpleNamespace(id=102, name="Fluent", scope_kind="fluent", scope_key="tab-2", project_id=None, flow_id=None)
    route = SimpleNamespace(kind="antigravity", provider_id="antigravity-plan", model_id="gemini-4-carbon", model_slug="antigravity-plan:gemini-4-carbon", effort=None)

    try:
        seed_needed = await acp.attach(actor, db_session=_StubDBSession(), chat=chat, route=route, prior=[])
        assert seed_needed is False
        assert len(captured_specs) == 1
        spec = captured_specs[0]
        assert spec.thinking is False
        assert spec.mcp_url == ""
        assert spec.mcp_token == ""
        assert spec.tool_names == []
        assert tools_attached_called is False
    finally:
        grants_mod.grants.revoke_chat("default", 102)


# ---------------------------------------------------------------------------
# 4. forks._consume_ephemeral multi-block text accumulation & tool reset
# ---------------------------------------------------------------------------


def _turn_ended(**overrides) -> ev.TurnEnded:
    fields = dict(
        session_id="sid-1",
        subtype="success",
        is_error=False,
        result="",
        taken_in=[],
        usage={},
        model_usage={},
        api_error_status=None,
        terminal_reason=None,
        error=None,
    )
    fields.update(overrides)
    return ev.TurnEnded(**fields)


async def test_consume_ephemeral_accumulates_text_blocks_and_resets_on_tool_use():
    class _FakeSession:
        def __init__(self, seq: list):
            self._seq = seq

        async def events(self):
            for item in self._seq:
                yield item

    # Claude multi-block JSONL reply joins directly without losing earlier blocks
    claude_seq = [
        ev.Text(text='{"fixed": "none"}\n', message_id=None, anchor=None),
        ev.Text(text='{"n": 1, "text": "one"}\n{"n": 2, "text": "two"}', message_id=None, anchor=None),
        _turn_ended(result="ignored when texts present"),
    ]
    text, err = await forks._consume_ephemeral(_FakeSession(claude_seq), timeout=5.0, driver_kind="claude")
    assert err is None
    assert text == '{"fixed": "none"}\n{"n": 1, "text": "one"}\n{"n": 2, "text": "two"}'

    # Antigravity multi-block text joins with "\n\n"
    agy_seq = [
        ev.Text(text="para one", message_id=None, anchor=None),
        ev.Text(text="para two", message_id=None, anchor=None),
        _turn_ended(),
    ]
    text_agy, err_agy = await forks._consume_ephemeral(_FakeSession(agy_seq), timeout=5.0, driver_kind="antigravity")
    assert err_agy is None
    assert text_agy == "para one\n\npara two"

    # ToolUse starts a new step: discard pre-tool narration, keep final answer blocks
    tool_seq = [
        ev.Text(text="Let me check.", message_id=None, anchor=None),
        ev.ToolUse(tool_use_id="c1", name="echo"),
        ev.Text(text="Final ", message_id=None, anchor=None),
        ev.Text(text="answer.", message_id=None, anchor=None),
        _turn_ended(),
    ]
    text_tool, err_tool = await forks._consume_ephemeral(_FakeSession(tool_seq), timeout=5.0, driver_kind="claude")
    assert err_tool is None
    assert text_tool == "Final answer."

    # Fallback to TurnEnded.result when no ev.Text arrived
    fallback_seq = [_turn_ended(result="fallback text")]
    text_fb, err_fb = await forks._consume_ephemeral(_FakeSession(fallback_seq), timeout=5.0, driver_kind="claude")
    assert err_fb is None
    assert text_fb == "fallback text"


# ---------------------------------------------------------------------------
# 5. forks._stream_ephemeral_events & stream_forked_turn (Claude + ACP)
# ---------------------------------------------------------------------------


async def test_stream_ephemeral_events_prefers_deltas_and_preserves_fallbacks():
    from agent_runtime.small_calls import PlanCallError

    class _FakeHarness:
        def __init__(self, seq: list, sid: str = "sid-stream-1"):
            self._seq = seq
            self.session_id = sid

        async def events(self):
            for item in self._seq:
                yield item

    # When TextDelta arrives, trailing full ev.Text is NOT duplicated
    meta: dict[str, Any] = {}
    seq_deltas = [
        ev.TextDelta(text="chunk1-"),
        ev.TextDelta(text="chunk2"),
        ev.Text(text="chunk1-chunk2", message_id=None, anchor=None),
        _turn_ended(result="chunk1-chunk2"),
    ]
    out = [
        d async for d in forks._stream_ephemeral_events(
            _FakeHarness(seq_deltas),
            parent_chat_id=1,
            driver_kind="claude",
            driver_name="claude",
            model_name="claude-plan:claude-haiku-5-5",
            meta_out=meta,
        )
    ]
    assert out == ["chunk1-", "chunk2"]
    assert meta["vendor_session_id"] == "sid-stream-1"

    # Without TextDelta, multi-block ev.Text on antigravity preserves "\n\n" separator
    seq_text = [
        ev.Text(text="block-a", message_id=None, anchor=None),
        ev.Text(text="block-b", message_id=None, anchor=None),
        _turn_ended(),
    ]
    out_text = [
        d async for d in forks._stream_ephemeral_events(
            _FakeHarness(seq_text),
            parent_chat_id=1,
            driver_kind="antigravity",
            driver_name="antigravity",
            model_name="antigravity-plan:gemini-4-carbon",
            meta_out={},
        )
    ]
    assert out_text == ["block-a", "\n\nblock-b"]

    # Error TurnEnded raises TurnFailed and records plan_limit hold in plan_pacing
    plan_pacing.reset()
    try:
        seq_err = [
            _turn_ended(
                subtype="error",
                is_error=True,
                error=errors.TurnError(error_type="plan_limit", message="Quota reached"),
            )
        ]
        with pytest.raises(scoped.TurnFailed) as exc_info:
            async for _ in forks._stream_ephemeral_events(
                _FakeHarness(seq_err, sid="sid-err"),
                parent_chat_id=7,
                driver_kind="claude",
                driver_name="claude",
                model_name="claude-plan:claude-haiku-5-5",
                meta_out={},
            ):
                pass
        assert exc_info.value.result.error_code == "plan_limit"
        assert exc_info.value.result.fork_mode == "isolated_stream"
        assert exc_info.value.result.vendor_session_id == "sid-err"
        with pytest.raises(PlanCallError):
            plan_pacing.check("claude")
    finally:
        plan_pacing.reset()


@pytest.mark.parametrize("driver_kind,model_slug,model_id", [
    ("claude", "claude-plan:claude-haiku-5-5", "claude-haiku-5-5"),
    ("antigravity", "antigravity-plan:gemini-4-carbon", "gemini-4-carbon"),
])
async def test_stream_forked_turn_end_to_end_and_early_cut_cleanup(
    monkeypatch, tmp_path, driver_kind: str, model_slug: str, model_id: str,
):
    from agent_runtime import tool_calls
    from ai_connections.antigravity import provider as agy_prov
    from ai_connections.claude import provider as claude_prov
    from config import get_settings

    class _FakeDBSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, _model, _chat_id):
            return SimpleNamespace(id=55, deleted_at=None, scope_kind="fluent", project_id=None, flow_id=None)

    fake_db = SimpleNamespace(async_session_maker=lambda: _FakeDBSession())
    fake_route = SimpleNamespace(
        kind=driver_kind, provider_id=f"{driver_kind}-plan",
        role="prompt_enhance", project_id=None,
        model_slug=model_slug, model_id=model_id, effort=None,
    )

    closed = asyncio.Event()
    captured_specs: list[ev.SessionSpec] = []

    class _FakeStreamHarness:
        def __init__(self, spec: ev.SessionSpec, **_kw):
            captured_specs.append(spec)
            self.spec = spec
            self.session_id = f"{driver_kind}-stream-sid-42"
            self.account = None

        async def start(self):
            return None

        async def send(self, _turn_input):
            return None

        async def events(self):
            yield ev.TextDelta(text=json.dumps({"fixed": "none"}) + "\n")
            yield ev.TextDelta(text=json.dumps({"n": 1, "text": "striped tabby cat in bright morning sun"}) + "\n")
            yield ev.TextDelta(text=json.dumps({"n": 2, "text": "fluffy ginger cat resting on warm stone"}) + "\n")
            yield ev.TextDelta(text=json.dumps({"n": 3, "text": "sleek black cat perched on wooden fence"}) + "\n")
            await asyncio.sleep(10)

        async def close(self):
            closed.set()

    monkeypatch.setattr(fluent_session, "_open_unfenced_chat", lambda *_a, **_kw: asyncio.sleep(0, result=55))
    monkeypatch.setattr(forks, "_db", lambda _pid: fake_db)
    monkeypatch.setattr(forks, "chat_route", lambda *_a, **_kw: asyncio.sleep(0, result=fake_route))
    monkeypatch.setattr(scoped, "kind_of", lambda _c: SimpleNamespace(thinking=False, correlation="prompt-program"))
    monkeypatch.setattr(tool_calls, "execution_workspace_dir", lambda _c: tmp_path)
    monkeypatch.setattr(get_settings(), "llm_providers", [])
    if driver_kind == "claude":
        monkeypatch.setattr(claude_driver, "ClaudeSession", _FakeStreamHarness)
        monkeypatch.setattr(claude_prov, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/claude")))
        monkeypatch.setattr(claude_prov, "chat_env", lambda _loc, env: env)
    else:
        monkeypatch.setattr(acp, "AcpSession", _FakeStreamHarness)
        monkeypatch.setattr(acp, "chat_store", lambda: acp.Store(home=str(tmp_path), owned=True))
        monkeypatch.setattr(acp, "known_account", lambda *_a, **_kw: None)
        monkeypatch.setattr(agy_prov, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/agy")))
        monkeypatch.setattr(agy_prov, "chat_env", lambda _loc, env: env)

    fluent_session.reset()
    plan_pacing.reset()

    ask = fluent_session.forked_ask(
        f"tab-{driver_kind}",
        profile_id="default",
        op="variant_write",
        label="Write variants: cat",
        include_parent_history=False,
        use_message_system_prompt=True,
        stream=True,
    )
    slot = variants.Slot(words="cat", prompt="a <cat> on a mat", span=(2, 7), kind="free")
    drawn = variants.Drawn(specs=[variants.Spec() for _ in range(variants.TURN)], short=[])
    sent = [{"role": "system", "content": "Write JSONL."}, {"role": "user", "content": "Write variants for ⟦cat⟧"}]

    cut_now = asyncio.Event()
    landed: list[dict[str, Any]] = []

    def on_landed(v: dict[str, Any]) -> bool:
        landed.append(v)
        if len(landed) >= 2:
            cut_now.set()
        return True

    turn = await variants.write_turn(slot, drawn, sent, ask=ask, landed=on_landed, cut=cut_now)
    assert turn.error == variants.CUT
    assert len(landed) >= 2
    await asyncio.wait_for(closed.wait(), timeout=2.0)

    assert len(captured_specs) == 1
    assert captured_specs[0].thinking is False
    assert captured_specs[0].stream_deltas is True
    assert captured_specs[0].persist is False
    assert captured_specs[0].tool_names == []

    trace = fluent_session._trace_store.get(("default", f"tab-{driver_kind}"), [])
    assert trace and trace[-1]["fork_mode"] == "isolated_stream"
    assert trace[-1]["vendor_session_id"] == f"{driver_kind}-stream-sid-42"
