"""Regression tests for Fluent scoped session performance, isolation, streaming,
reasoning control, ChatGPT plan compatibility, and profiler CoT-leak detection."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent_runtime.drivers import pydantic_ai as pydantic_driver
from agent_runtime.drivers import repair
from config import LLMEndpointConfig, LLMProviderModelConfig
import llm
from llm_http import StreamUnsupported, chatgpt_request_body
from prompt_programs import reader as pp_reader
from prompt_programs import session as fluent_session
from prompt_programs import slots as pp_slots
from prompt_programs import suggest as pp_suggest
from routes import models as models_route
from routes import prompt_enhancement as pe
from routes import settings as settings_route


# ---------------------------------------------------------------------------
# 1. Reasoning forwarding & legacy reasoning_method guard in llm._call_kwargs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_call_kwargs_applies_legacy_reasoning_method_without_reasoning_control():
    cfg = SimpleNamespace(
        get_model=lambda: "qwen3-30b",
        get_api_key=lambda: None,
        get_api_base=lambda: "http://local-llm.test:8000/v1",
        provider_kind="local",
        reasoning_control=None,
        reasoning_method="reasoning_effort",
        extra_body=None,
        content_policy_enabled=False,
        extra_system_prompt="",
    )
    kw = await llm._call_kwargs(
        cfg,
        [{"role": "user", "content": "hi"}],
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        max_tokens=300,
        temperature=0.1,
        session_id="chat-42",
    )
    assert kw["extra_body"] == {"reasoning_effort": "none"}
    assert kw["max_tokens"] == 300
    assert kw["temperature"] == 0.1
    assert kw["session_id"] == "chat-42"


# ---------------------------------------------------------------------------
# 2. ChatGPT plan end-to-end: wire body + StreamUnsupported clean fallback
# ---------------------------------------------------------------------------

def test_chatgpt_request_body_keeps_reasoning_none_and_strips_rejected_fields():
    body = chatgpt_request_body(
        "gpt-5.4",
        [
            {"role": "system", "content": "Return JSON only."},
            {"role": "user", "content": "Read slot 1"},
        ],
        {
            "max_tokens": 450,
            "temperature": 0.1,
            "extra_body": {"reasoning_effort": "none"},
        },
    )
    assert body["reasoning"] == {"effort": "none"}
    assert "max_output_tokens" not in body
    assert "max_tokens" not in body
    assert "temperature" not in body
    assert body["instructions"] == "Return JSON only."


@pytest.mark.asyncio
async def test_anthropic_stream_forked_turn_falls_back_through_variant_writer_without_trace_noise(monkeypatch):
    """The Anthropic API answers whole here (an OpenAI key and the ChatGPT plan stream: below)."""
    from contextlib import asynccontextmanager
    from agent_runtime import forks, scoped
    from prompt_programs import variants

    fake_cfg = SimpleNamespace(
        provider_kind="anthropic",
        get_api_base=lambda: "https://api.anthropic.com/v1",
        get_model=lambda: "claude-haiku",
    )
    fake_chat = SimpleNamespace(id=77, project_id=None, scope_kind="fluent", deleted_at=None)
    fake_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="chatgpt:gpt-5.4", effort="none")

    class _FakeDbSession:
        async def get(self, _model, cid):
            return fake_chat if cid == 77 else None

    class _FakeDb:
        @asynccontextmanager
        async def async_session_maker(self):
            yield _FakeDbSession()

    async def fake_resolve(_role, _project_id=None):
        return fake_cfg

    async def fake_chat_route(_db_session, _chat):
        return fake_route

    fallback_calls: List[Dict[str, Any]] = []

    async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
        fallback_calls.append({"profile_id": profile_id, "chat_id": chat_id, "kwargs": kwargs})
        lines = [json.dumps({"fixed": "none"})]
        for i in range(1, variants.TURN + 1):
            lines.append(json.dumps({"n": i, "text": f"striped tabby cat variant {i} in warm sunlight"}))
        return SimpleNamespace(
            text="\n".join(lines),
            driver="pydantic_ai",
            model="chatgpt:gpt-5.4",
            forked=False,
            fork_mode="isolated",
            fork_reason=None,
            parent_turn_count=0,
            parent_anchor_item_id=None,
            vendor_session_id=None,
            user_item_id=None,
        )

    async def fake_open_unfenced(_pid, _scope, _proj):
        return 77

    monkeypatch.setattr(forks, "_db", lambda _pid: _FakeDb())
    monkeypatch.setattr(forks, "chat_route", fake_chat_route)
    monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_resolve)
    monkeypatch.setattr(fluent_session, "_open_unfenced_chat", fake_open_unfenced)
    monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

    fluent_session.reset()
    scope = "anthropic-stream-fallback-test"
    ask = fluent_session.forked_ask(
        scope,
        profile_id="default",
        op="variant_write",
        label="Write variants: cat",
        include_parent_history=False,
        use_message_system_prompt=True,
        stream=True,
    )
    slot = variants.Slot(words="cat", prompt="a <cat> on a mat", span=(2, 7), kind="free")
    drawn = variants.Drawn(specs=[variants.Spec() for _ in range(variants.TURN)], short=[])
    sent = [
        {"role": "system", "content": "Write JSONL variants."},
        {"role": "user", "content": "Write variants for ⟦cat⟧"},
    ]

    turn = await variants.write_turn(slot, drawn, sent, ask=ask)
    assert not turn.error
    assert turn.streamed is False
    assert len(turn.variants) == variants.TURN
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["chat_id"] == 77
    assert fallback_calls[0]["kwargs"]["include_parent_history"] is False
    # Only the successful fallback ask_forked call should appear in the trace (no phantom stream entry)
    entries = fluent_session._trace_store.get(("default", scope), [])
    assert len(entries) == 1
    assert entries[0]["status"] == "completed"
    assert entries[0]["op"] == "variant_write"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["chatgpt", "openai"])
async def test_responses_api_isolated_fork_streams(monkeypatch, kind):
    """An isolated fork on the ChatGPT plan or an OpenAI key streams its reply (llm_stream_text)
    instead of asking for the whole of it."""
    from contextlib import asynccontextmanager
    from agent_runtime import forks

    fake_cfg = SimpleNamespace(provider_kind=kind, get_api_base=lambda: "https://api.openai.com/v1",
                               get_model=lambda: "gpt-6-luna")
    fake_chat = SimpleNamespace(id=78, project_id=None, scope_kind="fluent", deleted_at=None)
    fake_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="m", effort="none")

    class _FakeDbSession:
        async def get(self, _model, cid):
            return fake_chat if cid == 78 else None

    class _FakeDb:
        @asynccontextmanager
        async def async_session_maker(self):
            yield _FakeDbSession()

    async def fake_resolve(_role, _project_id=None):
        return fake_cfg

    async def fake_chat_route(_db_session, _chat):
        return fake_route

    async def fake_stream_text(config, messages, **kw):
        yield "a"
        yield "b"

    monkeypatch.setattr(forks, "_db", lambda _pid: _FakeDb())
    monkeypatch.setattr(forks, "chat_route", fake_chat_route)
    monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_resolve)
    monkeypatch.setattr("llm.llm_stream_text", fake_stream_text)
    got = [d async for d in forks.stream_forked_turn("default", 78, "Write", system_prompt="SYS")]
    assert got == ["a", "b"]


# ---------------------------------------------------------------------------
# 3. Headless single-step PydanticSession + RepairModel fixes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_repair_model_headless_never_fabricates_incomplete_text():
    from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.usage import RequestUsage

    seen_prompts: List[str] = []

    class EmptyModel(Model):
        @property
        def model_name(self) -> str:
            return "fake"

        @property
        def system(self) -> str:
            return "fake"

        async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
            if messages:
                last = messages[-1]
                for p in getattr(last, "parts", ()):
                    if isinstance(p, UserPromptPart) and isinstance(p.content, str):
                        seen_prompts.append(p.content)
            return ModelResponse(parts=[], usage=RequestUsage(), model_name="fake", finish_reason="stop")

    wrapped = repair.RepairModel(EmptyModel(), allow_incomplete_text=False)
    params = ModelRequestParameters(function_tools=[])
    resp = await wrapped.request([ModelRequest(parts=[UserPromptPart(content="Improve prompt")])], None, params)
    assert repair.text_of(resp) == ""
    assert repair.INCOMPLETE_TEXT not in repair.text_of(resp)
    # Tool-free nudge should not mention tool calls
    assert len(seen_prompts) == 2
    assert "tool call" not in seen_prompts[1].lower()


@pytest.mark.asyncio
async def test_pydantic_session_complete_isolated_short_circuits_history_and_retries_reasoning_budget(monkeypatch):
    calls: List[Dict[str, Any]] = []

    async def fake_get_effective(_role, _project_id=None):
        return SimpleNamespace(
            provider_kind="local",
            max_context_tokens=32768,
            max_output_tokens=8192,
            get_api_base=lambda: "http://local-llm.test:8000/v1",
            get_model=lambda: "glm-5.3-flash",
        )

    async def fake_llm_completion(config, outgoing, **kwargs):
        calls.append({"messages": outgoing, "kwargs": kwargs})
        if len(calls) == 1:
            return SimpleNamespace(
                content="",
                thinking="thinking filled the whole small budget",
                tool_calls=[],
                provider_state=None,
                quota=None,
                model="glm-5.3-flash",
                elapsed_seconds=0.5,
                finish_reason=SimpleNamespace(value="length"),
                usage=SimpleNamespace(
                    prompt_tokens=100,
                    completion_tokens=450,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                    cached_tokens_in_prompt=False,
                    reasoning_tokens=450,
                    context_tokens=100,
                ),
            )
        return SimpleNamespace(
            content='{"ok": true}',
            thinking="brief thought",
            tool_calls=[],
            provider_state=None,
            quota=None,
            model="glm-5.3-flash",
            elapsed_seconds=0.4,
            finish_reason=SimpleNamespace(value="stop"),
            usage=SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=60,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
                cached_tokens_in_prompt=False,
                reasoning_tokens=40,
                context_tokens=100,
            ),
        )

    monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_get_effective)
    monkeypatch.setattr("llm.llm_completion", fake_llm_completion)

    grant = SimpleNamespace(chat_key=("default", 1), ephemeral=True)
    route = SimpleNamespace(role="tool_assistant", project_id=None, model_slug="local:glm", effort="low")
    sess = pydantic_driver.PydanticSession(profile_id="default", chat_id=1, grant=grant, route=route, tool_scope="fluent")
    sess.thinking = False
    sess.scoped = True
    sess.max_steps = 1
    sess.tools_enabled = False
    sess.begin_turn(
        system_prompt="DEDICATED SYSTEM PROMPT",
        agent_context="prompt-program",
        include_history=False,
        max_tokens=450,
        temperature=0.1,
    )

    from pydantic_ai.messages import ModelRequest, UserPromptPart

    resp = await sess.complete([ModelRequest(parts=[UserPromptPart(content="Read slot 1")])])
    assert len(calls) == 2
    assert calls[0]["messages"][0] == {"role": "system", "content": "DEDICATED SYSTEM PROMPT"}
    assert calls[0]["kwargs"]["max_tokens"] == 450
    assert calls[0]["kwargs"]["temperature"] == 0.1
    assert calls[1]["kwargs"]["max_tokens"] == 2048
    assert repair.text_of(resp) == '{"ok": true}'


# ---------------------------------------------------------------------------
# 4. Prompt enhancement passes isolated fork options
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_complete_enhancement_text_uses_isolated_system_prompt(monkeypatch):
    captured: Dict[str, Any] = {}

    async def fail_ask_forked(*a, **kw):
        raise AssertionError("_complete_enhancement_text must run standalone, not on fluent_session")

    async def fake_llm_complete_text(
        config,
        messages,
        *,
        max_tokens=None,
        temperature=None,
        **kw,
    ):
        captured.update(
            config=config,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        return "A golden retriever standing in autumn leaves."

    monkeypatch.setattr(fluent_session, "ask_forked", fail_ask_forked)
    monkeypatch.setattr(pe, "llm_complete_text", fake_llm_complete_text)
    out = await pe._complete_enhancement_text(
        [{"role": "system", "content": "STYLE GUIDE"}, {"role": "user", "content": "dog outdoors"}],
        llm_config=SimpleNamespace(get_model=lambda: "test-model"),
        max_tokens=600,
        temperature=0.4,
    )
    assert out == "A golden retriever standing in autumn leaves."
    assert captured["messages"][0]["content"] == "STYLE GUIDE"
    assert captured["max_tokens"] == 600
    assert captured["temperature"] == 0.4


# ---------------------------------------------------------------------------
# 5. JSON extraction & kind_of resilience
# ---------------------------------------------------------------------------

def test_reader_json_and_suggest_json_extract_around_brief_prose_and_reject_truncated():
    assert pp_reader._json('Here is the JSON:\n```json\n{"slots": []}\n```') == {"slots": []}
    assert pp_reader._json('Sure! {"slots": [{"n": 1}]} hope that helps') == {"slots": [{"n": 1}]}
    with pytest.raises(pp_reader._Bad):
        pp_reader._json('{"slots": [{"n": 1')

    assert pp_suggest._json_object('Result: {"phrases": ["dog"], "adds": ["camera"]}.') == {
        "phrases": ["dog"],
        "adds": ["camera"],
    }
    assert pp_suggest._json_object('{"phrases": ["dog"') is None


# ---------------------------------------------------------------------------
# 6. Parallel isolated slot_read + superseding cancel_scope
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_slots_cancel_scope_cancels_inflight_reads_without_recording_failed():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_read():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(slow_read())
    await started.wait()
    pp_slots._scope_reads[("default", "scope-cancel-test")] = {("k1", "slot"): task}
    pp_slots.cancel_scope("scope-cancel-test", profile_id="default")
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# 7. Local profiler CoT-leak detection & low effort discovery (GLM-5.3-flash)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_profile_endpoint_detects_cot_leak_on_off_and_discovers_low_effort(monkeypatch):
    async def fake_completion(*_args, **kwargs):
        extra = kwargs.get("extra_body") or {}
        msgs = kwargs.get("messages") or []
        is_json_q = any('{"ok": true}' in str(m.get("content", "")) for m in msgs)
        if kwargs.get("tools"):
            return SimpleNamespace(
                content="",
                thinking="call weather",
                tool_calls=[SimpleNamespace(name="get_weather")],
                _raw=None,
                usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "high":
            return SimpleNamespace(
                content="The ball costs $0.05.",
                thinking="Let x be the ball...",
                tool_calls=[],
                _raw=None,
                usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "none" or (extra.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
            # Simulates GLM-5.3-flash: empty thinking field, but raw CoT spills into content!
            if is_json_q:
                content = 'The user wants me to return JSON only. They asked for {"ok": true}.{"ok": true}'
            else:
                content = "Simple factual question. Answer in one sentence.The capital of France is Paris."
            return SimpleNamespace(
                content=content,
                thinking="",
                tool_calls=[],
                _raw=None,
                usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "low":
            return SimpleNamespace(
                content='{"ok": true}',
                thinking="Return JSON only.",
                tool_calls=[],
                _raw=None,
                usage=SimpleNamespace(prompt_tokens=10),
            )
        return SimpleNamespace(
            content="Paris.",
            thinking="Capital of France is Paris.",
            tool_calls=[],
            _raw=None,
            usage=SimpleNamespace(prompt_tokens=10),
        )

    monkeypatch.setattr(llm, "llm_completion", fake_completion)
    scenarios, detected = await settings_route._profile_endpoint(
        LLMEndpointConfig(url="http://local-llm.test:8000/v1", model="glm-5.3-flash-abliterated-nvfp4", max_context_tokens=128000)
    )
    assert scenarios["thinking"].passed is True
    assert detected.reasoning_method == "reasoning_effort"
    assert detected.reasoning_mode == "always"
    assert detected.reasoning_levels == ["low", "high"]

    model = LLMProviderModelConfig(id="local:glm", model_id="glm-5.3-flash-abliterated-nvfp4", name="GLM")
    models_route._apply_local_profile(model, scenarios, detected, provider_kind="local")
    assert model.reasoning.mode == "required"
    assert model.reasoning.levels == ["low", "high"]
    assert model.reasoning.default == "high"
    assert model.reasoning.quick_task == "low"
    assert model.reasoning.wire_levels == {"low": "low", "high": "high"}


# ---------------------------------------------------------------------------
# 8. Sol Round 1 regressions (S1-S6)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scoped_variant_stream_with_cut_event_reaches_eof_and_cuts_cleanly_without_context_error(monkeypatch):
    """S1: cut-aware _consume must advance and close the stream in a single task/context."""
    from agent_runtime import scoped
    from llm_correlation import llm_correlation_context
    from prompt_programs import variants

    async def fake_open_unfenced(_pid, _scope, _proj):
        return 88

    async def fake_stream_forked_turn(profile_id, chat_id, text, **kwargs):
        meta_out = kwargs.get("meta_out")
        if isinstance(meta_out, dict):
            meta_out.update({"driver": "pydantic_ai", "model": "local:qwen38", "fork_mode": "isolated_stream"})
        with llm_correlation_context("prompt-program", chat_id=chat_id):
            yield json.dumps({"fixed": "none"}) + "\n"
            await asyncio.sleep(0)
            for i in range(1, variants.TURN + 1):
                yield json.dumps({"n": i, "text": f"striped tabby cat take {i} in crisp morning light"}) + "\n"
                await asyncio.sleep(0)

    monkeypatch.setattr(fluent_session, "_open_unfenced_chat", fake_open_unfenced)
    monkeypatch.setattr(scoped, "stream_forked_turn", fake_stream_forked_turn)
    fluent_session.reset()

    ask = fluent_session.forked_ask(
        "tab-s1-eof",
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

    # Case 1: unset cut event reaches EOF cleanly with zero ValueError on contextvar exit
    turn = await variants.write_turn(slot, drawn, sent, ask=ask, cut=asyncio.Event())
    assert not turn.error
    assert turn.streamed is True
    assert len(turn.variants) == variants.TURN

    # Case 2: cut event firing mid-stream closes the stream inside the same producer task/context
    cut_now = asyncio.Event()
    closed_cleanly = asyncio.Event()

    async def slow_stream_forked_turn(profile_id, chat_id, text, **kwargs):
        try:
            with llm_correlation_context("prompt-program", chat_id=chat_id):
                yield json.dumps({"fixed": "none"}) + "\n"
                yield json.dumps({"n": 1, "text": "striped tabby cat cut-check in crisp daylight"}) + "\n"
                await asyncio.sleep(10)
        finally:
            closed_cleanly.set()

    monkeypatch.setattr(scoped, "stream_forked_turn", slow_stream_forked_turn)
    landed: List[Dict[str, Any]] = []

    def on_landed(v: Dict[str, Any]) -> bool:
        landed.append(v)
        cut_now.set()
        return True

    turn_cut = await variants.write_turn(slot, drawn, sent, ask=ask, landed=on_landed, cut=cut_now)
    assert turn_cut.error == variants.CUT
    assert len(landed) == 1
    await asyncio.wait_for(closed_cleanly.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_suggest_end_session_and_supersede_cancel_inflight_with_canceled_flag(monkeypatch):
    """S2 & S3: ending a Fluent session or superseding /suggest cancels the in-flight fork
    and returns an explicit canceled flag so the editor never caches empty results."""
    from agent_runtime import scoped
    from prompt_programs import suggest as suggest_mod
    from routes import prompt_programs as rp

    live_chat: Dict[str, int] = {"tab-s2": 201}

    async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
        return live_chat.setdefault(key, 202)

    async def fake_chat_for(profile_id, kind_name, key):
        return live_chat.get(key)

    async def fake_end_key(profile_id, kind_name, key):
        return live_chat.pop(key, None) is not None

    monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end_key", fake_end_key)
    monkeypatch.setattr(rp, "get_current_profile", lambda: "p-s2")
    monkeypatch.setattr(suggest_mod, "model_name", lambda _proj=None: asyncio.sleep(0, result="test-model"))
    fluent_session.reset()

    started_end = asyncio.Event()
    canceled_end = asyncio.Event()

    async def blocking_suggest(*args, **kwargs):
        started_end.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            canceled_end.set()
            raise
        return {"phrases": [], "adds": []}

    monkeypatch.setattr(suggest_mod, "suggest", blocking_suggest)

    # S2: end_session cancels the in-flight /suggest task immediately
    req_task = asyncio.create_task(
        rp.suggest_slots(rp.SuggestRequest(prompt="a dog in a park", scope_key="tab-s2"))
    )
    await asyncio.wait_for(started_end.wait(), timeout=2.0)
    assert await fluent_session.end_session("tab-s2", profile_id="p-s2") is True
    await asyncio.wait_for(canceled_end.wait(), timeout=2.0)
    res_ended = await req_task
    assert res_ended == {"phrases": [], "adds": [], "canceled": True}

    # S3: superseding A -> B cancels A with canceled=True while B completes normally without canceled
    live_chat["tab-s2"] = 203
    started_a = asyncio.Event()
    canceled_a = asyncio.Event()

    async def controlled_suggest(prompt, **kwargs):
        if prompt == "prompt A":
            started_a.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                canceled_a.set()
                raise
        return {"phrases": [{"from": 0, "to": 8, "text": prompt, "kind": "scene", "way": "detail", "label": "scene"}], "adds": []}

    monkeypatch.setattr(suggest_mod, "suggest", controlled_suggest)
    task_a = asyncio.create_task(rp.suggest_slots(rp.SuggestRequest(prompt="prompt A", scope_key="tab-s2")))
    await asyncio.wait_for(started_a.wait(), timeout=2.0)
    res_b = await rp.suggest_slots(rp.SuggestRequest(prompt="prompt B", scope_key="tab-s2"))
    await asyncio.wait_for(canceled_a.wait(), timeout=2.0)
    res_a = await task_a
    assert res_a == {"phrases": [], "adds": [], "canceled": True}
    assert "canceled" not in res_b
    assert len(res_b["phrases"]) == 1


@pytest.mark.asyncio
async def test_slots_prepare_cached_or_slotless_cancels_obsolete_reads_and_blocks_older_dependents(tmp_path, monkeypatch):
    """S4: newest editor prepare cancels obsolete reads even when slotless or already cached,
    and background _settle_dependents for an older prompt never cancels newest reads."""
    from prompt_programs import program as prep

    fluent_session.reset()
    fluent_session._observe_chat_id("p-s4", "tab-s4", 401)
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_prepare_seq.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._waiters.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()

    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: asyncio.sleep(0, result="fp-s4"))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
    monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:401"))
    monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))

    # Case 1: removing the last slot (p is None) cancels in-flight reads for that scope
    started1 = asyncio.Event()
    canceled1 = asyncio.Event()

    async def slow_read():
        started1.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            canceled1.set()
            raise

    t1 = asyncio.create_task(slow_read())
    await started1.wait()
    skey = pp_slots._scope_bucket_key("tab-s4", "p-s4")
    assert skey is not None
    pp_slots._scope_reads[skey] = {("root", "old-flight"): t1}
    pp_slots._reads[("root", "old-flight")] = t1

    out_empty = await pp_slots.prepare("plain prompt with no slots", profile_id="p-s4", scope_key="tab-s4", start=True)
    assert out_empty == {"key": None, "slots": [], "choices": []}
    await asyncio.wait_for(canceled1.wait(), timeout=2.0)

    # Case 2: switching to a prompt whose slot is already cached (skips _start) still cancels old reads
    started2 = asyncio.Event()
    canceled2 = asyncio.Event()

    async def slow_read2():
        started2.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            canceled2.set()
            raise

    t2 = asyncio.create_task(slow_read2())
    await started2.wait()
    pp_slots._scope_reads[skey] = {("root", "obsolete-flight"): t2}
    pp_slots._reads[("root", "obsolete-flight")] = t2

    # Pre-seed the session reader cache for `{red|blue}` so prepare skips _start completely
    p_blue = await pp_slots._read_prompt("a {red|blue} car", "p-s4", None, None, None, "", None, scope_key="tab-s4")
    assert p_blue is not None
    key_blue = p_blue.parts()[0][2]
    fluent_session.reader_cache("tab-s4", profile_id="p-s4", session_id="chat:401").put_raw(key_blue, "color")

    start_calls: List[str] = []
    real_start = pp_slots._start
    monkeypatch.setattr(pp_slots, "_start", lambda p, force=False: (start_calls.append(p.key), real_start(p, force)))

    out_cached = await pp_slots.prepare("a {red|blue} car", profile_id="p-s4", scope_key="tab-s4", start=True)
    assert out_cached["reading"] is False
    assert start_calls == []
    await asyncio.wait_for(canceled2.wait(), timeout=2.0)

    # Case 3: _settle_dependents for an older prompt does not cancel newest editor prepare's reads
    newest_task = asyncio.create_task(asyncio.sleep(60))
    pp_slots._scope_reads[skey] = {("root", "newest-flight"): newest_task}
    pp_slots._reads[("root", "newest-flight")] = newest_task
    pp_slots._scope_latest_key[skey] = "newest-key"

    old_prompt = await pp_slots._read_prompt("a <blue> car\nat night", "p-s4", None, None, None, "", None, scope_key="tab-s4")
    owner_prompt = await pp_slots._read_prompt("a <blue> car", "p-s4", None, None, None, "", None, scope_key="tab-s4")
    assert old_prompt is not None and owner_prompt is not None
    key_slot = owner_prompt.parts()[0][2]
    seg_slot = next(seg for k, n, seg in pp_slots._marked(owner_prompt.parsed) if (k, n) == ("slot", 1))
    fluent_session.reader_cache("tab-s4", profile_id="p-s4", session_id="chat:401").put_raw(
        key_slot,
        {"kind": "free", "label": "color", "seen": pp_reader.seen_in(owner_prompt.parsed, seg_slot)},
    )
    assert pp_slots._needs_scene_check(old_prompt) is True
    pp_slots._waiters[("root", "shared-done")] = {old_prompt.key: old_prompt}
    pp_slots._settle_dependents([("root", "shared-done")], owner_prompt)
    await asyncio.sleep(0)
    try:
        assert start_calls == []
        assert not newest_task.cancelled()
    finally:
        newest_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await newest_task
        pp_slots._reads.pop(("root", "newest-flight"), None)
        pp_slots._scope_reads.pop(skey, None)
        pp_slots._scope_prepare_seq.pop(skey, None)
        pp_slots._scope_latest_key.pop(skey, None)
        pp_slots._waiters.clear()
        await pp_slots.idle()


@pytest.mark.asyncio
async def test_slots_check_job_does_not_mutate_flights_it_no_longer_owns(tmp_path, monkeypatch):
    """S5: a partially retained _check_job must not pop, carry, or re-read flights now owned by a newer task."""
    from prompt_programs import program as prep

    fluent_session.reset()
    fluent_session._observe_chat_id("p-s5", "tab-s5", 501)
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._waiters.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()

    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: asyncio.sleep(0, result="fp-s5"))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
    monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:501"))
    monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))

    p = await pp_slots._read_prompt("a <dog> in <snow>", "p-s5", None, None, None, "", None, scope_key="tab-s5")
    assert p is not None
    parts_meta = p.parts()
    (_, n1, key1), (_, n2, key2) = parts_meta[0], parts_meta[1]
    f1 = (p.root, key1)
    f2 = (p.root, key2)

    check_started = asyncio.Event()
    release_check = asyncio.Event()

    async def fake_changed_parts(items, *, ask, project_id):
        check_started.set()
        await release_check.wait()
        # Claim part 1 changed (would re-read + set _scenes) and part 2 kept (would carry + pop)
        return {1}

    monkeypatch.setattr(pp_reader, "changed_parts", fake_changed_parts)

    was1 = {"kind": "free", "label": "dog", "seen": {"marked": "a <dog>", "notes": [], "rest": "old"}}
    now1 = {"marked": "a <dog>", "notes": [], "rest": "new"}
    was2 = {"kind": "free", "label": "snow", "seen": {"marked": "in <snow>", "notes": [], "rest": "old"}}
    now2 = {"marked": "in <snow>", "notes": [], "rest": "new"}

    check_task = asyncio.create_task(
        pp_slots._check_job(p, [("slot", n1, key1, was1, now1), ("slot", n2, key2, was2, now2)])
    )
    pp_slots._reads[f1] = check_task
    pp_slots._reads[f2] = check_task
    await asyncio.wait_for(check_started.wait(), timeout=2.0)

    # Simulate rapid edit removing & re-adding slot 1: f1 is now owned by a brand-new task,
    # while f2 stays owned by check_task.
    replacement_task = asyncio.create_task(asyncio.sleep(60))
    pp_slots._reads[f1] = replacement_task

    try:
        release_check.set()
        await check_task

        # f1 must still belong to replacement_task, with no scene/_changed mutation from the stale check
        assert pp_slots._reads.get(f1) is replacement_task
        assert f1 not in pp_slots._scenes
        assert f1 not in pp_slots._changed
        # f2 (still owned by check_task) was carried and popped cleanly
        assert f2 not in pp_slots._reads
        assert p.cache().get_raw(key2) is not None
    finally:
        replacement_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await replacement_task
        pp_slots._reads.pop(f1, None)
        pp_slots._reads.pop(f2, None)
        pp_slots._waiters.clear()
        await pp_slots.idle()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_off_reply",
    [
        "I should return JSON.",
        '{"ok": true, "reasoning": "thinking leaked"}',
        '```json\n{"ok": true}\n``` trailing prose',
        '{"ok": "reasoning prose", "ok": true}',
    ],
)
async def test_profile_endpoint_rejects_short_non_json_reasoning_on_off_probe(monkeypatch, bad_off_reply):
    """S6: short non-JSON prose, extra JSON fields, or trailing prose on a closing fence
    must NOT pass the OFF probe."""
    async def fake_completion(*_args, **kwargs):
        extra = kwargs.get("extra_body") or {}
        msgs = kwargs.get("messages") or []
        is_json_q = any('{"ok": true}' in str(m.get("content", "")) for m in msgs)
        if kwargs.get("tools"):
            return SimpleNamespace(
                content="", thinking="call weather",
                tool_calls=[SimpleNamespace(name="get_weather")],
                _raw=None, usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "high":
            return SimpleNamespace(
                content="The ball costs $0.05.", thinking="Let x be...",
                tool_calls=[], _raw=None, usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "none" or (extra.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
            return SimpleNamespace(
                content=bad_off_reply if is_json_q else "Paris.",
                thinking="",
                tool_calls=[], _raw=None, usage=SimpleNamespace(prompt_tokens=10),
            )
        if extra.get("reasoning_effort") == "low":
            return SimpleNamespace(
                content='{"ok": true}', thinking="return json",
                tool_calls=[], _raw=None, usage=SimpleNamespace(prompt_tokens=10),
            )
        return SimpleNamespace(
            content="Paris.", thinking="Capital of France.",
            tool_calls=[], _raw=None, usage=SimpleNamespace(prompt_tokens=10),
        )

    monkeypatch.setattr(llm, "llm_completion", fake_completion)
    scenarios, detected = await settings_route._profile_endpoint(
        LLMEndpointConfig(url="http://local-llm.test:8000/v1", model="short-leak-model", max_context_tokens=128000)
    )
    assert scenarios["thinking"].passed is True
    assert detected.reasoning_method == "reasoning_effort"
    assert detected.reasoning_mode == "always"
    assert detected.reasoning_levels == ["low", "high"]


# ---------------------------------------------------------------------------
# 9. Sol Round 2 regressions (S1 nested full-queue cut, S4 cancel_obsolete, S9 rollover)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nested_scoped_stream_cut_while_queue_full_closes_all_generators_in_producer_task(monkeypatch):
    """S1 (Round 2): cutting a scoped variant stream while _pump is blocked on a full queue
    must explicitly close every nested async generator inside the producer task with zero
    ContextVar token errors."""
    import contextlib
    import gc
    from agent_runtime import forks as rt_forks
    from agent_runtime import scoped as rt_scoped
    import llm_http
    import llm_resolver
    from prompt_programs import variants

    class _FakeDBSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, _model, _chat_id):
            return SimpleNamespace(id=91, deleted_at=None, kind="fluent")

    fake_db = SimpleNamespace(async_session_maker=lambda: _FakeDBSession())
    fake_route = SimpleNamespace(kind="pydantic_ai", role="prompt_enhance", project_id=None, model_slug="local:qwen", model_id="qwen", effort=None)
    fake_cfg = SimpleNamespace(
        provider_kind="local",
        get_model=lambda: "qwen",
        get_api_key=lambda: None,
        get_api_base=lambda: "http://local-llm.test:8000/v1",
        reasoning_control=None,
        reasoning_method=None,
        extra_body=None,
        content_policy_enabled=False,
        extra_system_prompt="",
    )

    monkeypatch.setattr(fluent_session, "_open_unfenced_chat", lambda *_a, **_kw: asyncio.sleep(0, result=91))
    monkeypatch.setattr(rt_forks, "_db", lambda _pid: fake_db)
    monkeypatch.setattr(rt_forks, "chat_route", lambda *_a, **_kw: asyncio.sleep(0, result=fake_route))
    monkeypatch.setattr(rt_scoped, "kind_of", lambda _chat: SimpleNamespace(thinking=False, correlation="prompt-program"))
    monkeypatch.setattr(llm_resolver, "get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=fake_cfg))

    open_task: List[Any] = []
    close_task: List[Any] = []
    chunk3_yielded = asyncio.Event()
    closed = asyncio.Event()
    errors: List[BaseException] = []

    async def fake_astream_chat(**_kwargs):
        open_task.append(asyncio.current_task())
        try:
            yield json.dumps({"fixed": "none"}) + "\n"
            yield json.dumps({"n": 1, "text": "striped tabby cat in bright morning sun"}) + "\n"
            yield json.dumps({"n": 2, "text": "fluffy ginger cat resting on warm stone"}) + "\n"
            # By the time n=3 is yielded, queue(maxsize=1) is full and _pump blocks inside queue.put()
            chunk3_yielded.set()
            yield json.dumps({"n": 3, "text": "sleek black cat perched on wooden fence"}) + "\n"
            yield json.dumps({"n": 4, "text": "calico cat curled on an old velvet armchair"}) + "\n"
            await asyncio.sleep(10)
        except BaseException as exc:
            if not isinstance(exc, GeneratorExit):
                errors.append(exc)
            raise
        finally:
            close_task.append(asyncio.current_task())
            closed.set()

    monkeypatch.setattr(llm_http, "astream_chat", fake_astream_chat)
    fluent_session.reset()

    ask = fluent_session.forked_ask(
        "tab-s1-nested",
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
    landed: List[Dict[str, Any]] = []

    def on_landed(v: Dict[str, Any]) -> bool:
        landed.append(v)
        # Fire cut once n=2 lands (at which point _pump has already filled queue(maxsize=1)
        # and is blocked inside await queue.put() for chunk 3/4).
        if len(landed) >= 2:
            cut_now.set()
        return True

    loop_exceptions: List[Dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
    try:
        turn = await variants.write_turn(slot, drawn, sent, ask=ask, landed=on_landed, cut=cut_now)
        assert turn.error == variants.CUT
        assert len(landed) == 2
        assert chunk3_yielded.is_set()
        await asyncio.wait_for(closed.wait(), timeout=2.0)
        # Force GC to surface any unclosed nested asyncgen finalizing in the wrong context
        gc.collect()
        await asyncio.sleep(0)
        assert open_task and close_task
        assert close_task[0] is open_task[0]
        assert errors == []
        assert loop_exceptions == []
    finally:
        loop.set_exception_handler(prev_handler)


@pytest.mark.asyncio
async def test_cache_only_cancel_obsolete_cancels_reads_without_starting_work_or_session(tmp_path, monkeypatch):
    """S4 (Round 2): cache_only=True with cancel_obsolete=True cancels obsolete scope reads
    on slotless, cached, and unsupported replacements without starting reads or creating a session."""
    from prompt_programs import program as prep
    from routes import generation as gen_route
    from routes import prompt_programs as rp

    fluent_session.reset()
    fluent_session._observe_chat_id("p-s4b", "tab-s4b", 402)
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_prepare_seq.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()
    pp_slots._waiters.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()

    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: asyncio.sleep(0, result="fp-s4b"))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
    monkeypatch.setattr(rp, "get_current_profile", lambda: "p-s4b")

    create_calls: List[bool] = []

    async def fake_live_session_id(scope_key, *, profile_id=None, project_id=None, create=False):
        create_calls.append(bool(create))
        return "chat:402"

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))
    start_calls: List[str] = []
    monkeypatch.setattr(pp_slots, "_start", lambda p, force=False: start_calls.append(p.key))

    skey = pp_slots._scope_bucket_key("tab-s4b", "p-s4b")
    assert skey is not None

    async def _plant_read(tag: str):
        started = asyncio.Event()
        canceled = asyncio.Event()

        async def _slow():
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                canceled.set()
                raise

        task = asyncio.create_task(_slow())
        await started.wait()
        fl = ("root|chat:402", tag)
        pp_slots._reads[fl] = task
        pp_slots._scope_reads[skey] = {fl: task}
        pp_slots._scope_read_session[fl] = "chat:402"
        return task, canceled

    try:
        # 1. Slotless replacement via cache_only + cancel_obsolete
        _, canceled1 = await _plant_read("old-slotless")
        out1 = await pp_slots.prepare(
            "plain text without slots",
            profile_id="p-s4b",
            scope_key="tab-s4b",
            start=False,
            cancel_obsolete=True,
        )
        assert out1 == {"key": None, "slots": [], "choices": []}
        await asyncio.wait_for(canceled1.wait(), timeout=2.0)

        # 2. Cached replacement via cache_only + cancel_obsolete
        p_cached = await pp_slots._read_prompt("a {red|blue} car", "p-s4b", None, None, None, "", None, scope_key="tab-s4b")
        assert p_cached is not None
        fluent_session.reader_cache("tab-s4b", profile_id="p-s4b", session_id="chat:402").put_raw(
            p_cached.parts()[0][2], "color"
        )
        _, canceled2 = await _plant_read("old-cached")
        out2 = await pp_slots.prepare(
            "a {red|blue} car",
            profile_id="p-s4b",
            scope_key="tab-s4b",
            start=False,
            cancel_obsolete=True,
        )
        assert out2["reading"] is False
        assert out2["working"] is False
        await asyncio.wait_for(canceled2.wait(), timeout=2.0)

        # 3. Unsupported mode via /prepare route with cache_only=True, cancel_obsolete=True
        monkeypatch.setattr(
            gen_route,
            "prompt_enhance_context",
            lambda *_a, **_kw: {"program_supported": False, "mode": "ideogram_json", "enhance": {"input_image_count": 0}},
        )
        _, canceled3 = await _plant_read("old-unsupported")
        out3 = await rp.prepare(
            rp.PrepareRequest(
                tool_id="flux",
                prompt="some prompt",
                scope_key="tab-s4b",
                cache_only=True,
                cancel_obsolete=True,
            )
        )
        assert out3 == {"key": None, "unsupported": "ideogram_json"}
        await asyncio.wait_for(canceled3.wait(), timeout=2.0)

        assert start_calls == []
        assert all(c is False for c in create_calls)
    finally:
        pp_slots._reads.clear()
        pp_slots._scope_reads.clear()
        pp_slots._scope_read_session.clear()
        pp_slots._scope_prepare_seq.clear()
        pp_slots._scope_latest_key.clear()
        pp_slots._scope_latest_session.clear()
        pp_slots._waiters.clear()
        await pp_slots.idle()


@pytest.mark.asyncio
async def test_idle_sweep_rollover_does_not_self_cancel_discovering_suggest_or_prepare(tmp_path, monkeypatch):
    """S9: the first request (/suggest or slots.prepare) to discover a replacement chat after
    an idle sweep must cancel only retired chat-generation work and never invalidate itself."""
    from agent_runtime import scoped as rt_scoped
    from prompt_programs import program as prep
    from prompt_programs import suggest as suggest_mod
    from routes import prompt_programs as rp

    fluent_session.reset()
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_prepare_seq.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()
    pp_slots._waiters.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()

    # Seed retired chat 10 as previously observed for this tab scope
    fluent_session._observe_chat_id("p-s9", "tab-s9", 10)

    # DB now returns replacement chat 11 (simulating idle sweep + replacement open)
    current_chat = {"id": 11}

    async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
        return current_chat["id"]

    async def fake_chat_for(profile_id, kind_name, key):
        return current_chat["id"]

    monkeypatch.setattr(rt_scoped, "open_chat", fake_open_chat)
    monkeypatch.setattr(rt_scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(rp, "get_current_profile", lambda: "p-s9")
    monkeypatch.setattr(suggest_mod, "model_name", lambda _proj=None: asyncio.sleep(0, result="test-model"))

    # Part A: /suggest discovering replacement chat 11 must complete without self-canceling
    async def rollover_suggest(prompt, *, ask=None, **kwargs):
        # Simulate the fork observing replacement chat 11 during execution
        fluent_session._observe_chat_id("p-s9", "tab-s9", 11)
        await asyncio.sleep(0)
        return {"phrases": [{"from": 0, "to": 3, "text": "dog", "kind": "scene", "way": "detail", "label": "dog"}], "adds": []}

    monkeypatch.setattr(suggest_mod, "suggest", rollover_suggest)
    res = await rp.suggest_slots(rp.SuggestRequest(prompt="dog in a park", scope_key="tab-s9"))
    assert "canceled" not in res
    assert len(res["phrases"]) == 1

    # Part A2: an older in-flight /suggest bound to retired chat 11 IS canceled when chat 12 is discovered
    started_old = asyncio.Event()
    canceled_old = asyncio.Event()

    async def slow_old_suggest(prompt, **kwargs):
        fluent_session._observe_chat_id("p-s9", "tab-s9", 11)
        started_old.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            canceled_old.set()
            raise

    monkeypatch.setattr(suggest_mod, "suggest", slow_old_suggest)
    old_suggest_req = asyncio.create_task(rp.suggest_slots(rp.SuggestRequest(prompt="old prompt", scope_key="tab-s9")))
    await asyncio.wait_for(started_old.wait(), timeout=2.0)

    # Another request observes replacement chat 12 -> must cancel old_suggest_req bound to chat 11
    fluent_session._observe_chat_id("p-s9", "tab-s9", 12)
    await asyncio.wait_for(canceled_old.wait(), timeout=2.0)
    old_res = await old_suggest_req
    assert old_res == {"phrases": [], "adds": [], "canceled": True}

    # Part B: slots.prepare discovering replacement chat 13 cancels retired chat:12 flight
    # and still starts reads (reading=True, working=True) for chat:13
    current_chat["id"] = 13
    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: asyncio.sleep(0, result="fp-s9"))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)

    started_read13 = asyncio.Event()

    async def fake_unified_parse_job(p, flights, *, force=False):
        started_read13.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(pp_slots, "_unified_parse_job", fake_unified_parse_job)

    skey = pp_slots._scope_bucket_key("tab-s9", "p-s9")
    assert skey is not None
    old_flight_started = asyncio.Event()
    old_flight_canceled = asyncio.Event()

    async def old_flight_job():
        old_flight_started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            old_flight_canceled.set()
            raise

    old_task = asyncio.create_task(old_flight_job())
    await old_flight_started.wait()
    old_fl = ("p-s9|tab-s9|chat:12", "retired-key")
    pp_slots._reads[old_fl] = old_task
    pp_slots._scope_reads[skey] = {old_fl: old_task}
    pp_slots._scope_read_session[old_fl] = "chat:12"

    try:
        out = await pp_slots.prepare(
            "a <dog> in <snow>",
            profile_id="p-s9",
            scope_key="tab-s9",
            start=True,
        )
        assert out["reading"] is True
        assert out["working"] is True
        await asyncio.wait_for(old_flight_canceled.wait(), timeout=2.0)
        await asyncio.wait_for(started_read13.wait(), timeout=2.0)
    finally:
        await pp_slots.idle()
        pp_slots._reads.clear()
        pp_slots._scope_reads.clear()
        pp_slots._scope_read_session.clear()
        pp_slots._scope_prepare_seq.clear()
        pp_slots._scope_latest_key.clear()
        pp_slots._scope_latest_session.clear()
        pp_slots._waiters.clear()


@pytest.mark.asyncio
async def test_prepare_rollover_during_model_fingerprint_rejects_retired_chat(tmp_path, monkeypatch):
    """S9 (Round 3): if a chat rollover happens during model_fingerprint() inside _read_prompt,
    slots.prepare must bail before assembly without starting reads or storing an entry."""
    from agent_runtime import scoped as rt_scoped
    from prompt_programs import program as prep

    fluent_session.reset()
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_prepare_seq.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()
    pp_slots._waiters.clear()

    fluent_session._observe_chat_id("p-s9b", "tab-s9b", 20)
    monkeypatch.setattr(rt_scoped, "open_chat", lambda *_a, **_kw: asyncio.sleep(0, result=20))
    monkeypatch.setattr(rt_scoped, "chat_for", lambda *_a, **_kw: asyncio.sleep(0, result=20))

    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)

    start_calls: List[str] = []
    on_prepared_calls: List[Any] = []
    monkeypatch.setattr(pp_slots, "_start", lambda p, force=False: start_calls.append(p.key))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: on_prepared_calls.append(a))

    async def rolling_fingerprint(_proj=None):
        # Simulate another request discovering replacement chat 21 while model_fingerprint runs
        fluent_session._observe_chat_id("p-s9b", "tab-s9b", 21)
        return "fp-s9b"

    monkeypatch.setattr(prep, "model_fingerprint", rolling_fingerprint)

    try:
        out = await pp_slots.prepare(
            "a <dog> in <snow>",
            profile_id="p-s9b",
            scope_key="tab-s9b",
            start=True,
        )
        assert out == {"key": None, "rolled_over": True}
        assert start_calls == []
        assert on_prepared_calls == []
        assert list((tmp_path / "programs").glob("*.json")) == []
    finally:
        await pp_slots.idle()
        pp_slots._reads.clear()
        pp_slots._scope_reads.clear()
        pp_slots._scope_read_session.clear()
        pp_slots._scope_prepare_seq.clear()
        pp_slots._scope_latest_key.clear()
        pp_slots._scope_latest_session.clear()
        pp_slots._waiters.clear()


@pytest.mark.asyncio
async def test_prepare_teardown_during_live_session_discovery_rejects_none_session(tmp_path, monkeypatch):
    """S9 (Round 4) & S14: if an idle sweep advances teardown generation while live_session_id() is
    opening the chat (causing it to return none:<epoch>), slots.prepare and /prepare must return
    a distinct rolled_over result (no slots array) without starting slot work or storing an entry."""
    from agent_runtime import scoped as rt_scoped
    from prompt_programs import program as prep
    from routes import generation as gen_route
    from routes import prompt_programs as rp

    fluent_session.reset()
    pp_slots._reads.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_prepare_seq.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()
    pp_slots._waiters.clear()

    store = prep.ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: asyncio.sleep(0, result="fp-s9c"))
    monkeypatch.setattr(rp, "get_current_profile", lambda: "p-s9c")
    monkeypatch.setattr(
        gen_route,
        "prompt_enhance_context",
        lambda *_a, **_kw: {"program_supported": True, "mode": "flux", "enhance": {"input_image_count": 0}},
    )

    start_calls: List[str] = []
    on_prepared_calls: List[Any] = []
    monkeypatch.setattr(pp_slots, "_start", lambda p, force=False: start_calls.append(p.key))
    monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: on_prepared_calls.append(a))

    async def sweeping_open_chat(profile_id, kind_name, key, *, project_id=None):
        # Simulate idle sweep advancing _scope_end_revs during open_chat so _open_unfenced_chat raises ScopeEnded
        rev_key = (profile_id, kind_name, key)
        rt_scoped._scope_end_revs[rev_key] = rt_scoped._scope_end_revs.get(rev_key, 0) + 1
        return 30

    monkeypatch.setattr(rt_scoped, "open_chat", sweeping_open_chat)

    try:
        out = await rp.prepare(
            rp.PrepareRequest(
                tool_id="flux",
                prompt="a <dog> in <snow>",
                scope_key="tab-s9c",
                cache_only=False,
            )
        )
        assert out == {"key": None, "rolled_over": True}
        assert "slots" not in out
        assert start_calls == []
        assert on_prepared_calls == []
        assert list((tmp_path / "programs").glob("*.json")) == []
    finally:
        rt_scoped._scope_end_revs.pop(("p-s9c", fluent_session.KIND, "tab-s9c"), None)
        await pp_slots.idle()
        pp_slots._reads.clear()
        pp_slots._scope_reads.clear()
        pp_slots._scope_read_session.clear()
        pp_slots._scope_prepare_seq.clear()
        pp_slots._scope_latest_key.clear()
        pp_slots._scope_latest_session.clear()
        pp_slots._waiters.clear()


@pytest.mark.asyncio
async def test_suggest_route_survives_inflight_parse_cancel_under_base_http_middleware(monkeypatch):
    """Canceling unified_parse's inflight task during scope reset must not leak CancelledError.

    Starlette's BaseHTTPMiddleware turns an uncaught CancelledError from an endpoint into
    ``RuntimeError('No response returned.')``. When ``clear_scope_state`` cancels
    ``ParseState.inflight`` without marking the outer ``/suggest`` task in
    ``_canceled_suggest_tasks`` (for example on a retired-chat rollover), ``ensure_parsed``
    must raise ``StaleSessionError`` instead of leaking ``CancelledError`` into HTTP.
    """
    import httpx
    from fastapi import FastAPI
    from core.slowtrace import SlowtraceMiddleware
    from prompt_programs import session as fluent_session, suggest as suggest_mod
    from routes import prompt_programs as rp

    profile = "p-cancel-crash"
    scope = "tab-cancel-crash"
    sid = "chat:41"
    started = asyncio.Event()
    fluent_session._observe_chat_id(profile, scope, 41)

    async def fake_live_session_id(*_a, **_kw):
        return sid

    async def fake_model_name(_proj=None):
        return "test-model"

    def fake_parent_ask(*_a, **_kw):
        async def _ask(*_ia, **_ikw):
            started.set()
            await asyncio.sleep(5)
            return "{}"
        return _ask

    monkeypatch.setattr(rp, "get_current_profile", lambda: profile)
    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "parent_ask", fake_parent_ask)
    monkeypatch.setattr(suggest_mod, "model_name", fake_model_name)

    app = FastAPI()
    app.add_middleware(SlowtraceMiddleware)
    app.include_router(rp.router)

    async def _cancel_inflight():
        await asyncio.wait_for(started.wait(), timeout=2.0)
        # Cancel ParseState.inflight via clear_scope_state with retired_chat_id=41 while
        # the active suggest task has not been bound to retired_chat_id=41.
        fluent_session.clear_scope_state(scope, profile_id=profile, retired_chat_id=41)

    canceler = asyncio.create_task(_cancel_inflight())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/prompt-programs/suggest",
                json={"prompt": "a farmer in rural Vietnam", "scope_key": scope},
            )
        await canceler
        assert resp.status_code == 200
        assert resp.json() == {"phrases": [], "adds": [], "canceled": True}
    finally:
        if not canceler.done():
            canceler.cancel()
        fluent_session.clear_scope_state(scope, profile_id=profile)


@pytest.mark.asyncio
async def test_ensure_parsed_raises_stale_session_when_inflight_task_canceled(monkeypatch):
    """External cancellation of ParseState.inflight raises StaleSessionError, not CancelledError."""
    from prompt_programs import session as fluent_session, unified_parse

    profile = "p-ensure-cancel"
    scope = "tab-ensure-cancel"
    sid = "chat:42"
    started = asyncio.Event()
    fluent_session._observe_chat_id(profile, scope, 42)

    async def fake_ask(*_a, **_kw):
        started.set()
        await asyncio.sleep(5)
        return "{}"

    async def _cancel_inflight():
        await asyncio.wait_for(started.wait(), timeout=2.0)
        fluent_session.clear_scope_state(scope, profile_id=profile, retired_chat_id=42)

    canceler = asyncio.create_task(_cancel_inflight())
    try:
        with pytest.raises(fluent_session.StaleSessionError):
            await unified_parse.ensure_parsed(
                scope,
                "a farmer in rural Vietnam",
                profile_id=profile,
                session_id=sid,
                model="test-model",
                ask=fake_ask,
                for_suggest=True,
            )
        await canceler
    finally:
        if not canceler.done():
            canceler.cancel()
        fluent_session.clear_scope_state(scope, profile_id=profile)


@pytest.mark.asyncio
async def test_run_scoped_suggest_distinguishes_inner_and_outer_cancellation():
    """Inner task cancellation returns (None, True); outer caller cancellation still propagates."""
    from prompt_programs import session as fluent_session

    # 1. Inner task raises CancelledError while outer caller is NOT canceled.
    async def inner_cancels_self():
        raise asyncio.CancelledError()

    res, canceled = await fluent_session.run_scoped_suggest(
        "tab-inner-cancel", inner_cancels_self, profile_id="p-cancel-scope"
    )
    assert res is None
    assert canceled is True

    # 2. Outer caller IS canceled -> inner task gets canceled and CancelledError propagates.
    started = asyncio.Event()
    inner_canceled = asyncio.Event()

    async def slow_inner():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            inner_canceled.set()
            raise

    outer = asyncio.create_task(
        fluent_session.run_scoped_suggest("tab-outer-cancel", slow_inner, profile_id="p-cancel-scope")
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    await asyncio.wait_for(inner_canceled.wait(), timeout=2.0)
