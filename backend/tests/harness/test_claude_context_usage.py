"""The Claude driver reports the window's fill from the last request, not the turn's summed prompts."""
from __future__ import annotations

import asyncio

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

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
    session.client, session.session_id, session._inventory_checked, session._context = (
        _Client([*steps, result]), "s", True, None)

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
