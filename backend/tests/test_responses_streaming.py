"""Streamed Responses API turns (llm_http.astream_chat for the ``openai`` and ``chatgpt`` provider
kinds, llm.llm_stream_text on the ChatGPT plan): text deltas as they arrive, refusals kept apart
from the text, a plan token refreshed and transient failures retried only before the first text,
and the plan's pacing turn held for the whole stream."""
from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
import pytest

import chatgpt_auth
import llm
import llm_http
from agent_runtime import plan_pacing
from config import LLMEndpointConfig

_CLIENT = httpx.AsyncClient
MESSAGES = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]


def _token(account_id: str = "acct_1") -> str:
    claims = {"exp": int(time.time()) + 3600,
              "https://api.openai.com/auth": {"chatgpt_account_id": account_id, "chatgpt_plan_type": "plus"}}
    return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"


@pytest.fixture(autouse=True)
def _isolated_chatgpt_state(monkeypatch, tmp_path):
    from tests.helpers.chatgpt_fake import MemoryStore

    chatgpt_auth._token_store.set_override(MemoryStore())
    monkeypatch.setattr(chatgpt_auth.app_dirs, "get_data_dir", lambda: tmp_path)
    yield
    chatgpt_auth._token_store.set_override(None)


@pytest.fixture
def no_sleep(monkeypatch):
    async def _no_sleep(seconds):
        return None
    monkeypatch.setattr(llm_http.asyncio, "sleep", _no_sleep)


def _sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


def _delta(text: str) -> dict:
    return {"type": "response.output_text.delta", "delta": text}


def _completed(text: str = "", *, refusal: str = "", usage: dict | None = None) -> dict:
    content = ([{"type": "output_text", "text": text}] if text else []) + \
        ([{"type": "refusal", "refusal": refusal}] if refusal else [])
    return {"type": "response.completed", "response": {
        "id": "resp_1", "status": "completed",
        "output": [{"type": "message", "content": content}] if content else [],
        "usage": usage or {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                           "output_tokens_details": {"reasoning_tokens": 0}},
    }}


_OVERLOADED = {"type": "response.failed", "response": {"error": {
    "code": "server_is_overloaded", "message": "Our servers are currently overloaded. Please try again later."}}}


def _transport(monkeypatch, responses):
    """Each request gets the next response (status, body); the last one repeats. Returns the requests."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = responses[min(len(seen) - 1, len(responses) - 1)]
        return httpx.Response(status, headers={"content-type": "text/event-stream"}, content=body)

    monkeypatch.setattr(llm_http.httpx, "AsyncClient",
                        lambda **kw: _CLIENT(**kw, transport=httpx.MockTransport(respond)))
    return seen


async def _stream(**kw) -> list[str]:
    kw.setdefault("model", "gpt-6-luna")
    kw.setdefault("messages", MESSAGES)
    return [d async for d in llm_http.astream_chat(**kw)]


# --------------------------------------------------------------------------- the API-key route


async def test_openai_streams_text_deltas_from_the_responses_api(monkeypatch):
    seen = _transport(monkeypatch, [(200, _sse(
        {"type": "response.created", "response": {"id": "resp_1"}},
        {"type": "response.reasoning_summary_text.delta", "delta": "hmm"},
        _delta('{"n": 1, '), _delta('"text": "a"}'),
        _completed('{"n": 1, "text": "a"}', usage={"input_tokens": 100, "output_tokens": 7, "total_tokens": 107,
                                                   "output_tokens_details": {"reasoning_tokens": 0},
                                                   "input_tokens_details": {"cached_tokens": 90}}),
    ))])
    usage: dict = {}
    got = await _stream(api_key="sk-test", api_base="https://api.openai.com/v1", provider_kind="openai",
                        max_tokens=300, extra_body={"reasoning_effort": "none"}, usage_out=usage)
    assert got == ['{"n": 1, ', '"text": "a"}']   # never the reasoning
    assert str(seen[0].url) == "https://api.openai.com/v1/responses"
    body = json.loads(seen[0].content)
    assert body["stream"] is True and body["store"] is True
    assert body["instructions"] == "Be brief." and body["max_output_tokens"] == 300
    assert body["reasoning"] == {"effort": "none"}
    assert seen[0].headers["Authorization"] == "Bearer sk-test"
    assert usage["prompt_tokens"] == 100 and usage["completion_tokens"] == 7
    assert usage["completion_tokens_details"]["reasoning_tokens"] == 0
    assert usage["prompt_tokens_details"]["cached_tokens"] == 90


async def test_reasoning_yields_heartbeats_only_when_asked(monkeypatch):
    events = _sse({"type": "response.reasoning_text.delta", "delta": "hmm"}, _delta("a"), _completed("a"))
    _transport(monkeypatch, [(200, events)])
    assert await _stream(api_key="k", api_base="https://api.openai.com/v1", provider_kind="openai",
                         emit_thinking_heartbeat=True) == ["", "a"]


async def test_a_refusal_yields_no_text_and_is_kept_apart(monkeypatch):
    _transport(monkeypatch, [(200, _sse(
        {"type": "response.refusal.delta", "delta": "I can't help with that."},
        {"type": "response.refusal.done", "refusal": "I can't help with that."},
        _completed(refusal="I can't help with that."),
    ))])
    assert await _stream(api_key="k", api_base="https://api.openai.com/v1", provider_kind="openai") == []


def test_the_whole_reply_keeps_a_refusal_out_of_the_text():
    data = _completed(refusal="I can't help with that.")["response"]
    message = llm_http._responses_to_chat(data, "gpt-6-luna").choices[0].message
    assert message.content is None
    assert message.refusal == "I can't help with that."
    both = _completed("partial", refusal="no more")["response"]
    message = llm_http._responses_to_chat(both, "gpt-6-luna").choices[0].message
    assert message.content == "partial" and message.refusal == "no more"


async def test_a_refusal_with_no_output_items_is_still_read_from_its_deltas(monkeypatch):
    """The terminal event need not repeat the output: the streamed refusal is what the reply was."""
    out: dict = {}
    _transport(monkeypatch, [(200, _sse(
        {"type": "response.refusal.delta", "delta": "No."},
        {"type": "response.completed", "response": {"id": "r", "output": [], "usage": {}}},
    ))])
    async for _ in llm_http._responses_sse(
        "https://api.openai.com/v1/responses", {"input": []}, {}, deadline=time.monotonic() + 30, label="OpenAI",
        http_error=lambda r: RuntimeError("http"), stream_error=lambda p, c: RuntimeError("stream"), out=out,
    ):
        pass
    message = llm_http._responses_to_chat(out["response"], "m").choices[0].message
    assert message.content is None and message.refusal == "No."


async def test_openai_http_errors_keep_their_provider_error(monkeypatch, no_sleep):
    _transport(monkeypatch, [(400, json.dumps({"error": {"message": "bad", "code": "invalid_prompt"}}).encode())])
    with pytest.raises(llm_http.LLMProviderHTTPError):
        await _stream(api_key="k", api_base="https://api.openai.com/v1", provider_kind="openai")


async def test_anthropic_still_answers_whole():
    with pytest.raises(llm_http.StreamUnsupported):
        await _stream(api_key="k", api_base="https://api.anthropic.com/v1", provider_kind="anthropic")


# --------------------------------------------------------------------------- the ChatGPT plan


async def test_chatgpt_streams_to_the_public_endpoint_with_the_plan_body(monkeypatch):
    seen = _transport(monkeypatch, [(200, _sse(_delta("a"), _delta("b"), _completed("ab")))])
    cleared = []
    monkeypatch.setattr(chatgpt_auth, "clear_usage_limit", lambda: cleared.append(1))
    got = await _stream(api_key="tok", api_base="https://chatgpt.com/backend-api/codex", provider_kind="chatgpt",
                        max_tokens=300, temperature=0.4)
    assert got == ["a", "b"]
    assert str(seen[0].url) == chatgpt_auth.RESPONSES_URL
    body = json.loads(seen[0].content)
    assert body["stream"] is True and body["store"] is False
    assert "max_output_tokens" not in body and "temperature" not in body
    assert seen[0].headers["User-Agent"] == chatgpt_auth.USER_AGENT
    assert cleared == [1]


async def test_chatgpt_401_before_any_text_refreshes_the_token_once(monkeypatch):
    fresh = _token("acct_new")
    seen = _transport(monkeypatch, [(401, b"{}"), (200, _sse(_delta("ok"), _completed("ok")))])
    refreshes = []

    async def refresh(force_refresh=False):
        refreshes.append(force_refresh)
        return fresh

    monkeypatch.setattr(chatgpt_auth, "get_access_token", refresh)
    assert await _stream(api_key=_token("acct_old"), provider_kind="chatgpt") == ["ok"]
    assert refreshes == [True]
    assert [r.headers["Authorization"] for r in seen] == [f"Bearer {_token('acct_old')}", f"Bearer {fresh}"]


async def test_chatgpt_a_second_401_tells_the_user_to_sign_in(monkeypatch):
    seen = _transport(monkeypatch, [(401, b"{}")])

    async def refresh(force_refresh=False):
        return _token()

    monkeypatch.setattr(chatgpt_auth, "get_access_token", refresh)
    with pytest.raises(llm_http.ChatGPTPlanHTTPError) as exc:
        await _stream(api_key=_token(), provider_kind="chatgpt")
    assert exc.value.chatgpt_plan_error[0] == "chatgpt_not_signed_in"
    assert len(seen) == 2


async def test_chatgpt_usage_limit_mid_stream_is_noted_and_never_retried(monkeypatch, no_sleep):
    noted = []
    monkeypatch.setattr(chatgpt_auth, "note_usage_limit", lambda **kw: noted.append(kw))
    seen = _transport(monkeypatch, [(200, _sse({"type": "response.failed", "response": {"error": {
        "code": "subscription_sharing_usage_limit_exceeded", "message": "limit", "resets_in_seconds": 600}}}))])
    with pytest.raises(llm_http.ChatGPTPlanStreamError) as exc:
        await _stream(api_key="tok", provider_kind="chatgpt")
    assert exc.value.chatgpt_plan_error[0] == "chatgpt_rate_limited"
    assert exc.value.resets_at and noted and noted[0]["resets_at"] == exc.value.resets_at
    assert len(seen) == 1


async def test_chatgpt_overload_before_any_text_is_retried_and_counts_against_the_plan(monkeypatch, no_sleep):
    seen = _transport(monkeypatch, [(200, _sse(_OVERLOADED)), (200, _sse(_delta("ok"), _completed("ok")))])
    turn = plan_pacing.turn_of("chatgpt")
    assert await _stream(api_key="tok", provider_kind="chatgpt", plan_turn=turn) == ["ok"]
    assert len(seen) == 2 and seen[0].content == seen[1].content
    assert turn["sent"] == 2
    assert plan_pacing._plan("chatgpt").starts == 1, "the retry takes a start of its own"


async def test_chatgpt_failure_after_text_is_never_replayed(monkeypatch, no_sleep):
    seen = _transport(monkeypatch, [(200, _sse(_delta("par"), _OVERLOADED)), (200, _sse(_completed("whole")))])
    got = []
    with pytest.raises(llm_http.ChatGPTPlanStreamError):
        async for delta in llm_http.astream_chat(model="gpt-6-luna", messages=MESSAGES, api_key="tok",
                                                 provider_kind="chatgpt"):
            got.append(delta)
    assert got == ["par"] and len(seen) == 1


async def test_chatgpt_stream_that_ends_without_completing_fails_loudly(monkeypatch, no_sleep):
    _transport(monkeypatch, [(200, _sse(_delta("a")))])
    with pytest.raises(llm_http.LLMStreamError):
        await _stream(api_key="tok", provider_kind="chatgpt")


# --------------------------------------------------------------------------- llm_stream_text on the plan


def _plan_config() -> LLMEndpointConfig:
    return LLMEndpointConfig(url=chatgpt_auth.API_BASE_URL, model="gpt-6-luna", provider_kind="chatgpt",
                             api_key="tok")


async def test_a_streamed_small_call_holds_its_plan_turn_for_the_whole_stream(monkeypatch):
    running = []

    async def fake_astream(**kw):
        running.append(plan_pacing.running("chatgpt"))
        assert kw["plan_turn"] == {"kind": "chatgpt", "sent": 0}
        yield "a"
        running.append(plan_pacing.running("chatgpt"))
        yield "b"

    monkeypatch.setattr(llm_http, "astream_chat", fake_astream)
    got = [d async for d in llm.llm_stream_text(_plan_config(), MESSAGES)]
    assert got == ["a", "b"]
    assert running == [1, 1]
    assert plan_pacing.running("chatgpt") == 0
    assert plan_pacing._plan("chatgpt").starts == 1


async def test_a_streamed_small_call_waits_its_turn_with_heartbeats(monkeypatch):
    monkeypatch.setattr(plan_pacing, "CONCURRENCY", 1)
    monkeypatch.setattr(llm, "_PACED_HEARTBEAT_SECONDS", 0.01)

    async def fake_astream(**kw):
        yield "x"

    monkeypatch.setattr(llm_http, "astream_chat", fake_astream)
    await plan_pacing.acquire("chatgpt")   # another call holds the plan's only slot
    got: list[str] = []

    async def read():
        async for d in llm.llm_stream_text(_plan_config(), MESSAGES, emit_thinking_heartbeat=True):
            got.append(d)

    reader = asyncio.create_task(read())
    await asyncio.sleep(0.05)
    assert got and set(got) == {""}, "alive while it waits, no text yet"
    plan_pacing.release("chatgpt")
    await reader
    assert got[-1] == "x" and plan_pacing.running("chatgpt") == 0


async def test_a_stream_closed_while_waiting_passes_its_turn_on(monkeypatch):
    monkeypatch.setattr(plan_pacing, "CONCURRENCY", 1)
    monkeypatch.setattr(llm, "_PACED_HEARTBEAT_SECONDS", 0.01)
    await plan_pacing.acquire("chatgpt")
    stream = llm.llm_stream_text(_plan_config(), MESSAGES, emit_thinking_heartbeat=True)
    assert await stream.__anext__() == ""
    await stream.aclose()
    plan_pacing.release("chatgpt")
    assert plan_pacing.running("chatgpt") == 0


async def test_a_plan_limit_on_a_stream_holds_the_plans_small_calls(monkeypatch):
    async def fake_astream(**kw):
        err = llm_http.ChatGPTPlanStreamError("limit", "subscription_sharing_usage_limit_exceeded")
        raise err
        yield ""  # pragma: no cover

    monkeypatch.setattr(llm_http, "astream_chat", fake_astream)
    with pytest.raises(llm_http.ChatGPTPlanStreamError):
        async for _ in llm.llm_stream_text(_plan_config(), MESSAGES):
            pass
    assert plan_pacing.running("chatgpt") == 0
    with pytest.raises(Exception):
        await plan_pacing.acquire("chatgpt")   # held: new small calls fail at once


async def test_a_chat_turns_stream_takes_no_small_call_turn(monkeypatch):
    async def fake_astream(**kw):
        assert kw.get("plan_turn") is None
        assert plan_pacing.running("chatgpt") == 0
        yield "a"

    monkeypatch.setattr(llm_http, "astream_chat", fake_astream)
    assert [d async for d in llm.llm_stream_text(_plan_config(), MESSAGES, small_call=False)] == ["a"]
