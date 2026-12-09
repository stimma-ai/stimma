"""Small calls on subscription plans take turns (agent_runtime.plan_pacing).

Fluent, Improve and the other small calls can ask for dozens of model calls at
once. On a Claude, Antigravity or ChatGPT plan they run a few at a time per
plan, across every thread and event loop, start at a modest rate, put people
ahead of background work, and stop asking the plan for a while after it says
its limit is reached. Nothing here reaches a real plan: the ChatGPT transport
is a counting stand-in.
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agent_runtime import errors, plan_pacing
from agent_runtime.small_calls import PlanCallError
from config import LLMConfig


@pytest.fixture(autouse=True)
def two_at_once(monkeypatch):
    """These tests count against a cap of two; the shipped cap is checked in test_plan_small_calls."""
    monkeypatch.setattr(plan_pacing, "CONCURRENCY", 2)


@pytest.fixture
def fast_starts(monkeypatch):
    """No start-rate pause, for tests about the number running at once."""
    monkeypatch.setattr(plan_pacing, "STARTS_PER_MINUTE", 600_000.0)
    monkeypatch.setattr(plan_pacing, "START_BURST", 1000)


class Gauge:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.now = 0
        self.peak = 0
        self.calls = 0

    def __enter__(self):
        with self.lock:
            self.now += 1
            self.calls += 1
            self.peak = max(self.peak, self.now)

    def __exit__(self, *exc):
        with self.lock:
            self.now -= 1


async def _paced(kind: str, gauge: Gauge, seconds: float = 0.03, background=None) -> None:
    await plan_pacing.acquire(kind, background=background)
    try:
        with gauge:
            await asyncio.sleep(seconds)
    finally:
        plan_pacing.release(kind)


async def test_at_most_two_run_at_once_across_threads_and_event_loops(fast_starts):
    gauge = Gauge()

    def other_loop() -> None:
        async def many():
            await asyncio.gather(*(_paced("claude", gauge) for _ in range(6)))
        asyncio.run(many())

    threads = [threading.Thread(target=other_loop) for _ in range(3)]
    for thread in threads:
        thread.start()
    await asyncio.gather(*(_paced("claude", gauge) for _ in range(6)))
    for thread in threads:
        await asyncio.to_thread(thread.join)
    assert gauge.calls == 24 and gauge.peak == 2
    assert plan_pacing.running("claude") == 0


async def test_calls_start_at_a_modest_rate_after_a_short_burst(monkeypatch):
    monkeypatch.setattr(plan_pacing, "STARTS_PER_MINUTE", 600.0)   # one every 0.1 s
    monkeypatch.setattr(plan_pacing, "START_BURST", 2)
    starts: list[float] = []

    async def quick() -> None:
        await plan_pacing.acquire("antigravity")
        starts.append(time.monotonic())
        plan_pacing.release("antigravity")

    began = time.monotonic()
    await asyncio.gather(*(quick() for _ in range(6)))
    assert len(starts) == 6
    assert starts[1] - began < 0.05                    # the burst starts at once
    assert starts[-1] - began >= 0.35                  # the other four wait about 0.1 s each
    gaps = [b - a for a, b in zip(starts[2:], starts[3:])]
    assert all(gap >= 0.08 for gap in gaps), gaps


async def test_people_go_ahead_of_background_work(fast_starts):
    from llm_correlation import llm_correlation_context

    for _ in range(2):
        await plan_pacing.acquire("claude")
    order: list[str] = []

    async def wait(name: str, background: bool) -> None:
        if background:
            with llm_correlation_context("prompt-program"):   # Fluent reading and writing variants
                await plan_pacing.acquire("claude")
        else:
            await plan_pacing.acquire("claude")
        order.append(name)

    waiting = [asyncio.create_task(wait("variants 1", True)), asyncio.create_task(wait("variants 2", True))]
    await asyncio.sleep(0.01)
    waiting.append(asyncio.create_task(wait("improve", False)))
    await asyncio.sleep(0.01)
    plan_pacing.release("claude")
    await asyncio.sleep(0.01)
    assert order == ["improve"]
    plan_pacing.release("claude")
    plan_pacing.release("claude")
    await asyncio.gather(*waiting)
    assert order == ["improve", "variants 1", "variants 2"]
    for _ in range(2):
        plan_pacing.release("claude")
    assert plan_pacing.running("claude") == 0


async def test_a_call_given_up_while_waiting_passes_its_turn_on(fast_starts):
    for _ in range(2):
        await plan_pacing.acquire("claude")
    gone = asyncio.create_task(plan_pacing.acquire("claude"))
    later = asyncio.create_task(plan_pacing.acquire("claude"))
    await asyncio.sleep(0.01)
    gone.cancel()
    plan_pacing.release("claude")
    await asyncio.wait_for(later, 1)
    assert plan_pacing.running("claude") == 2
    plan_pacing.release("claude")
    plan_pacing.release("claude")
    assert plan_pacing.running("claude") == 0


async def test_after_a_plan_limit_new_calls_fail_at_once_until_it_resets(fast_starts):
    soon = (datetime.now(timezone.utc) + timedelta(seconds=1.2)).isoformat()
    limit = errors.TurnError("plan_limit", "Claude plan limit reached.", resets_at=soon)
    plan_pacing.note("claude", PlanCallError(limit))
    with pytest.raises(PlanCallError) as raised:
        await plan_pacing.acquire("claude")
    assert raised.value.code == "plan_limit" and raised.value.resets_at == soon
    assert plan_pacing.running("claude") == 0
    await plan_pacing.acquire("antigravity")   # another plan isn't held
    plan_pacing.release("antigravity")
    await asyncio.sleep(1.3)
    await plan_pacing.acquire("claude")         # past the reset, one call asks again
    plan_pacing.release("claude")


async def test_a_call_waiting_to_start_does_not_start_once_the_plan_is_held(monkeypatch):
    monkeypatch.setattr(plan_pacing, "STARTS_PER_MINUTE", 600.0)   # one every 0.1 s
    monkeypatch.setattr(plan_pacing, "START_BURST", 1)
    await plan_pacing.acquire("claude")
    waiting = asyncio.create_task(plan_pacing.acquire("claude"))   # sleeps for its start
    await asyncio.sleep(0.02)
    plan_pacing.note("claude", PlanCallError(errors.TurnError("signed_out", "Sign in to Claude")))
    with pytest.raises(PlanCallError):
        await waiting
    plan_pacing.release("claude")
    assert plan_pacing.running("claude") == 0


async def test_a_later_error_does_not_shorten_a_known_reset(fast_starts):
    later = (datetime.now(timezone.utc) + timedelta(seconds=200)).isoformat()
    plan_pacing.note("claude", PlanCallError(errors.TurnError("plan_limit", "limit", resets_at=later)))
    plan_pacing.note("claude", PlanCallError(errors.TurnError("plan_limit", "limit")))   # no reset time
    assert plan_pacing._plan("claude").held_until - time.monotonic() > 150


async def test_a_far_reset_holds_for_a_few_minutes_at_most(fast_starts, monkeypatch):
    held: list[float] = []
    real = plan_pacing._hold
    monkeypatch.setattr(plan_pacing, "_hold", lambda kind, seconds, error, why: (held.append(seconds),
                                                                               real(kind, seconds, error, why)))
    week = (datetime.now(timezone.utc) + timedelta(days=6)).isoformat()
    plan_pacing.note("antigravity", PlanCallError(errors.TurnError("plan_limit", "limit", resets_at=week)))
    plan_pacing.note("claude", PlanCallError(errors.TurnError("signed_out", "Sign in")))
    plan_pacing.note("claude", PlanCallError(errors.TurnError("llm_provider_unavailable", "busy")))
    assert held[0] > 0 and plan_pacing._plan("antigravity").held_until - time.monotonic() <= plan_pacing.HOLD_MAX
    assert held[1] == plan_pacing.HOLD_SIGNED_OUT and len(held) == 2   # a busy plan isn't held


# ---------------------------------------------------------------------------
# ChatGPT plan small calls: one request each, in Stimma's own process
# ---------------------------------------------------------------------------

CHATGPT = LLMConfig(url="https://api.openai.com/v1", model="gpt-luna", api_key="stand-in", provider_kind="chatgpt",
                    model_route_id="chatgpt-plan:gpt-luna")


@pytest.fixture
def chatgpt(monkeypatch):
    """The ChatGPT plan's transport replaced by a counting stand-in."""
    import llm_http

    state = {"gauge": Gauge(), "fail": None, "seconds": 0.05}

    async def respond(*, model, messages, api_key, api_base=None, **kwargs):
        with state["gauge"]:
            await asyncio.sleep(state["seconds"])
            if state["fail"] is not None:
                raise state["fail"]
        return llm_http._responses_to_chat({"id": "r", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}, model)

    monkeypatch.setattr(llm_http, "_acompletion_chatgpt", respond)
    return state


async def test_chatgpt_small_calls_run_two_at_a_time(chatgpt, fast_starts):
    from llm import llm_complete_batch

    results = await llm_complete_batch(CHATGPT, [f"prompt {i}" for i in range(8)], max_concurrency=50)
    assert results == [("ok", None)] * 8
    assert chatgpt["gauge"].calls == 8 and chatgpt["gauge"].peak == 2
    assert plan_pacing.peak["chatgpt"] == 2


async def test_a_chatgpt_chat_turn_does_not_wait_for_small_calls(chatgpt, fast_starts):
    from llm import llm_completion

    for _ in range(2):
        await plan_pacing.acquire("chatgpt")
    reply = await asyncio.wait_for(llm_completion(CHATGPT, [{"role": "user", "content": "hi"}], small_call=False), 2)
    assert reply.content == "ok"
    for _ in range(2):
        plan_pacing.release("chatgpt")


async def test_a_chatgpt_usage_limit_holds_new_calls_without_asking_again(chatgpt, fast_starts):
    from llm import llm_completion
    from llm_http import ChatGPTPlanHTTPError, classify_provider_http_error
    from llm_resolver import LLMUnavailableError

    url = "https://api.openai.com/v1/responses"
    response = httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded",
                                                   "message": "limit"}},
                              request=httpx.Request("POST", url))
    chatgpt["fail"] = ChatGPTPlanHTTPError(response)
    message = [{"role": "user", "content": "hi"}]
    with pytest.raises(ChatGPTPlanHTTPError):
        await llm_completion(CHATGPT, message)
    assert chatgpt["gauge"].calls == 1
    chatgpt["fail"] = None
    for _ in range(5):
        with pytest.raises(LLMUnavailableError) as raised:
            await llm_completion(CHATGPT, message)
        assert classify_provider_http_error(raised.value) == ("chatgpt_rate_limited", "ChatGPT plan limit reached.")
    assert chatgpt["gauge"].calls == 1   # nothing more was sent
    assert plan_pacing.running("chatgpt") == 0


async def test_a_chatgpt_limit_holds_until_the_reset_its_response_gave(chatgpt, fast_starts):
    from llm import llm_completion
    from llm_http import ChatGPTPlanHTTPError

    url = "https://api.openai.com/v1/responses"
    response = httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}},
                              request=httpx.Request("POST", url))
    error = ChatGPTPlanHTTPError(response)
    error.resets_at = (datetime.now(timezone.utc) + timedelta(seconds=240)).isoformat()
    chatgpt["fail"] = error
    with pytest.raises(ChatGPTPlanHTTPError):
        await llm_completion(CHATGPT, [{"role": "user", "content": "hi"}])
    assert plan_pacing._plan("chatgpt").held_until - time.monotonic() > 200
