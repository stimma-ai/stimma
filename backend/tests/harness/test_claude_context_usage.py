"""The Claude driver reports the window's fill from the last request, not the turn's summed prompts."""
from __future__ import annotations

import asyncio

from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

from agent_runtime.drivers import base as ev
from agent_runtime.drivers.claude import ClaudeSession
from agent_runtime.usage import TurnUsage


def _assistant(text: str, prompt: int, cached: int) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-opus-5-5",
                            usage={"input_tokens": prompt, "cache_read_input_tokens": cached,
                                   "cache_creation_input_tokens": 100, "output_tokens": 50})


class _Client:
    def __init__(self, messages):
        self.messages = messages

    async def receive_messages(self):
        for message in self.messages:
            yield message


def test_context_is_the_last_request_and_the_window_is_claude_codes():
    # Six requests in one turn, each re-sending ~50k of cached prompt: the summed prompt is ~300k.
    steps = [_assistant(f"step {i}", 10, 50_000 + i * 1_000) for i in range(6)]
    result = ResultMessage(
        subtype="success", duration_ms=60_000, duration_api_ms=60_000, is_error=False, num_turns=6,
        session_id="s", usage={"input_tokens": 60, "cache_read_input_tokens": 315_000,
                               "cache_creation_input_tokens": 600, "output_tokens": 300},
        model_usage={"claude-opus-5-5": {"contextWindow": 1_000_000}})
    session = ClaudeSession.__new__(ClaudeSession)
    session.client, session.session_id, session._inventory_checked, session._context, session._window = (
        _Client([*steps, result]), "s", True, None, 0)

    async def collect():
        return [e async for e in session.events()]

    ended = [e for e in asyncio.run(collect()) if isinstance(e, ev.TurnEnded)][0]
    usage = TurnUsage()
    usage.add(ended.usage, ended.duration_ms, "claude-opus-5-5")
    meta = usage.metadata()
    assert meta["context_tokens"] == 10 + 55_000 + 100
    assert meta["context_window"] == 1_000_000
    assert meta["prompt_tokens"] == 315_660  # billing totals keep the sum


def test_no_reported_context_is_unknown_not_the_sum():
    usage = TurnUsage()
    usage.add({"input_tokens": 10, "cache_read_input_tokens": 300_000})
    assert usage.metadata()["context_tokens"] == 0


def _events(messages):
    session = ClaudeSession.__new__(ClaudeSession)
    session.client, session.session_id, session._inventory_checked, session._context, session._window = (
        _Client(messages), "s", True, None, 0)

    async def collect():
        return [e async for e in session.events()]

    return asyncio.run(collect())


def test_compaction_reports_its_start_its_sizes_and_a_failure():
    # As Claude Code 2.1.325 sends them (seen in test_claude_capabilities' compaction probe).
    done = _events([
        SystemMessage(subtype="status", data={"status": "compacting", "compact_output_chars": 0}),
        SystemMessage(subtype="status", data={"status": None, "compact_result": "success"}),
        SystemMessage(subtype="compact_boundary", data={"compact_metadata": {
            "trigger": "auto", "pre_tokens": 990_002, "post_tokens": 484}}),
    ])
    assert [type(e).__name__ for e in done] == ["Compacting", "Compacted"]
    assert (done[1].trigger, done[1].pre_tokens, done[1].post_tokens, done[1].failed) == ("auto", 990_002, 484, None)

    failed = _events([
        SystemMessage(subtype="status", data={"status": "compacting"}),
        SystemMessage(subtype="status", data={"status": None, "compact_result": "failed",
                                              "compact_error": "Conversation too long"}),
    ])
    assert [type(e).__name__ for e in failed] == ["Compacting", "Compacted"]
    assert failed[1].failed == "Conversation too long"


def test_a_result_without_model_usage_keeps_the_window():
    # An early stop or error can end a turn with no modelUsage: the window stays the one reported before.
    def result(model_usage):
        return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                             session_id="s", usage={"input_tokens": 1}, model_usage=model_usage)

    ends = [e for e in _events([_assistant("a", 10, 1_000), result({"m": {"contextWindow": 1_000_000}}),
                                result(None)]) if isinstance(e, ev.TurnEnded)]
    assert [e.usage.get("context_window") for e in ends] == [1_000_000, 1_000_000]
