"""Normalized usage for the chat UI's ``llm_usage`` event and item metadata."""
from __future__ import annotations

from typing import Any, Optional


class TurnUsage:
    """Token totals across one run (cumulative, as Stimma's own loop reports them) plus plan windows."""

    def __init__(self) -> None:
        self.prompt = 0
        self.completion = 0
        self.cache_read = 0
        self.cache_write = 0
        self.reasoning = 0
        self.context = 0  # the last request's prompt size, when the driver reports it
        self.context_window = 0  # the model's window, when the harness reports it
        self.seconds = 0.0
        self.model = ""
        self.windows: dict[str, float] = {}

    def add(self, usage: Optional[dict[str, Any]], duration_ms: int = 0, model: str = "") -> None:
        usage = usage or {}
        self.prompt += int(usage.get("input_tokens") or 0)
        self.completion += int(usage.get("output_tokens") or 0)
        self.cache_read += int(usage.get("cache_read_input_tokens") or 0)
        self.cache_write += int(usage.get("cache_creation_input_tokens") or 0)
        self.reasoning += int(usage.get("reasoning_tokens") or 0)
        if usage.get("context_tokens"):
            self.context = int(usage["context_tokens"])
        if usage.get("context_window"):
            self.context_window = int(usage["context_window"])
        self.seconds += duration_ms / 1000.0
        if model:
            self.model = model

    def window(self, kind: Optional[str], utilization: Optional[float]) -> None:
        if kind and utilization is not None:
            self.windows[kind] = float(utilization)

    def metadata(self) -> dict:
        total_prompt = self.prompt + self.cache_read + self.cache_write
        return {
            "prompt_tokens": total_prompt,
            "completion_tokens": self.completion,
            "total_tokens": total_prompt + self.completion,
            "reasoning_tokens": self.reasoning,
            "cache_creation_input_tokens": self.cache_write,
            "cache_read_input_tokens": self.cache_read,
            "model": self.model,
            "elapsed_seconds": round(self.seconds, 2),
            "tokens_per_second": round(self.completion / self.seconds, 1) if self.seconds else 0,
            "estimated_prompt_tokens": 0,
            # Never the summed prompt: a turn of many requests sums far past the window.
            "context_tokens": self.context,
            "context_window": self.context_window,
        }

    def broadcast(self, chat_id: int) -> dict:
        data = {"chat_id": chat_id, **self.metadata(), "cumulative_llm_seconds": round(self.seconds, 2),
                "finish_reason": "stop"}
        quota = {}
        if "five_hour" in self.windows:
            quota["session_percent"] = round(self.windows["five_hour"] * 100, 1)
        weekly = [v for k, v in self.windows.items() if k.startswith("seven_day")]
        if weekly:
            quota["weekly_percent"] = round(max(weekly) * 100, 1)
        if quota:
            data["quota"] = quota
        return data
