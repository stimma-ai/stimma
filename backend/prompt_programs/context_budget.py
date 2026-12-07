"""Context-window budget, token estimation, and rollover helpers for Fluent sessions.

Fluent sessions use instantaneous, zero-LLM-call context rollover instead of
summarization or native compaction:

- Soft rollover ceiling: ``min(int(model_context_window * 0.60), 128_000)`` tokens,
  with a conservative default fallback window (``128_000`` -> ``76_800`` soft ceiling)
  whenever a model's context window isn't known.
- Token accounting prefers real driver-reported usage tokens whenever available,
  falling back to a fast ``ceil(chars / 4)`` estimate otherwise.
- Both parent sessions and persistent per-slot writer forks track their own
  cumulative context against the active soft ceiling and roll over instantaneously
  before crossing it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

CONTEXT_UTILIZATION_RATIO: float = 0.60
MAX_FLUENT_CONTEXT_BUDGET: int = 128_000
DEFAULT_CONTEXT_WINDOW: int = 128_000
CHARS_PER_TOKEN: int = 4
TURN_OVERHEAD_TOKENS: int = 8
IMAGE_TOKEN_ESTIMATE: int = 1_000

_WINDOW_SOURCE_PRIORITY: Dict[str, int] = {
    "default": 0,
    "local_config": 1,
    "catalog": 2,
    "provider": 3,
    "driver": 4,
}


def soft_context_budget(model_context_window: Optional[int]) -> int:
    """Return the soft rollover ceiling: ``min(int(window * 0.60), 128_000)`` tokens."""
    if model_context_window is None or isinstance(model_context_window, bool):
        window = DEFAULT_CONTEXT_WINDOW
    else:
        try:
            window = int(model_context_window)
        except (TypeError, ValueError):
            window = DEFAULT_CONTEXT_WINDOW
    if window <= 0:
        window = DEFAULT_CONTEXT_WINDOW
    return max(1, min(int(window * CONTEXT_UTILIZATION_RATIO), MAX_FLUENT_CONTEXT_BUDGET))


def estimate_chars_tokens(char_count: int) -> int:
    """Fast ceiling ``chars / 4`` token estimate."""
    if char_count <= 0:
        return 0
    return (int(char_count) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def estimate_tokens(text: Optional[str]) -> int:
    """Estimate tokens in ``text`` using the ``chars / 4`` heuristic."""
    if not text:
        return 0
    return estimate_chars_tokens(len(text))


def estimate_turn_input_tokens(text: Optional[str], *, image_count: int = 0) -> int:
    """Estimate incoming prompt tokens for a single user turn."""
    base = estimate_tokens(text)
    img_tok = max(0, int(image_count or 0)) * IMAGE_TOKEN_ESTIMATE
    if base == 0 and img_tok == 0:
        return 0
    return base + img_tok + TURN_OVERHEAD_TOKENS


def _pos_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv > 0 else None


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _usage_get(usage: Any, key: str) -> Any:
    if isinstance(usage, dict):
        return usage.get(key)
    return getattr(usage, key, None)


def extract_usage_tokens(usage: Any) -> Tuple[Optional[int], Optional[int]]:
    """Extract ``(cumulative_context_tokens_after_turn, context_window)`` from driver usage.

    Supports both normalized ``TurnUsage.metadata()`` dicts, raw driver ``TurnEnded.usage``
    dicts, and ``llm.Usage`` dataclasses. Returns ``(None, window)`` when prompt/context
    token counts were not reported so callers fall back to char/4 estimation.
    """
    if usage is None:
        return None, None
    window = _pos_int(_usage_get(usage, "context_window"))

    prompt_side = _pos_int(_usage_get(usage, "context_tokens"))
    if prompt_side is None:
        prompt_side = _pos_int(_usage_get(usage, "prompt_tokens"))
    if prompt_side is None:
        raw_input = (
            _nonneg_int(_usage_get(usage, "input_tokens"))
            + _nonneg_int(_usage_get(usage, "cache_read_input_tokens"))
            + _nonneg_int(_usage_get(usage, "cache_creation_input_tokens"))
        )
        if raw_input > 0:
            prompt_side = raw_input

    if prompt_side is None:
        return None, window

    completion_side = (
        _nonneg_int(_usage_get(usage, "completion_tokens"))
        or _nonneg_int(_usage_get(usage, "output_tokens"))
    )
    return prompt_side + completion_side, window


def resolve_context_window_sync(
    *,
    model_slug: Optional[str] = None,
    observed_window: Optional[int] = None,
    profile_id: Optional[str] = None,
) -> Tuple[int, str]:
    """Resolve ``(context_window, source)`` purely from driver observation, settings, or catalog.

    Never performs network I/O or credential hydration.
    """
    obs = _pos_int(observed_window)
    if obs is not None:
        return obs, "driver"

    try:
        from config import get_settings
        import llm_resolver

        settings = get_settings()
        slug = llm_resolver.normalize_model_slug(model_slug) if model_slug else None
        if not slug:
            slug = llm_resolver.normalize_model_slug(
                settings.get_role_model_slug("tool_assistant", profile_id=profile_id)
            )

        if slug:
            # 1. Check configured provider models directly for their true raw context window.
            for provider in getattr(settings, "llm_providers", ()):
                if getattr(provider, "deleted_at", None):
                    continue
                for model in getattr(provider, "models", ()):
                    if model.id == slug or model.model_id == slug:
                        win = _pos_int(getattr(model, "max_context_tokens", None))
                        if win is not None:
                            return win, "provider"

            # 2. Catalog lookup (cloud / starter catalog slugs).
            entry = llm_resolver._lookup_catalog(slug)
            if isinstance(entry, dict):
                win = _pos_int(entry.get("max_context_tokens"))
                if win is not None:
                    return win, "catalog"

            # 3. Legacy local endpoint role config.
            if slug == "local":
                role_cfg = llm_resolver._wire_role_config("tool_assistant")
                ep = getattr(role_cfg, "endpoint", None) if role_cfg is not None else None
                win = _pos_int(getattr(ep, "max_context_tokens", None))
                if win is not None:
                    return win, "local_config"

            # 4. Auto fallback to first enabled provider model.
            if slug == "auto":
                fallback = llm_resolver._fallback_provider_model_config(role="tool_assistant")
                win = _pos_int(getattr(fallback, "max_context_tokens", None))
                if win is not None:
                    return win, "provider"
    except Exception:  # noqa: BLE001 - safe fallback in isolated unit tests
        pass

    return DEFAULT_CONTEXT_WINDOW, "default"


async def resolve_context_window(
    *,
    project_id: Optional[int] = None,
    model_slug: Optional[str] = None,
    observed_window: Optional[int] = None,
    profile_id: Optional[str] = None,
) -> Tuple[int, str]:
    """Resolve ``(context_window, source)`` honoring project-level ``tool_assistant`` overrides."""
    obs = _pos_int(observed_window)
    if obs is not None:
        return obs, "driver"

    slug = model_slug
    if not slug and project_id is not None:
        try:
            import llm_resolver

            slug = await llm_resolver.resolve_role_model_slug("tool_assistant", project_id)
        except Exception:  # noqa: BLE001 - safe fallback without DB
            slug = None

    return resolve_context_window_sync(
        model_slug=slug, observed_window=observed_window, profile_id=profile_id,
    )


def format_rollover_reason(
    kind: str,
    *,
    current_tokens: int,
    incoming_tokens: int,
    budget: int,
    window: int,
) -> str:
    """Format a concise, inspectable rollover reason string."""
    projected = max(0, int(current_tokens)) + max(0, int(incoming_tokens))
    return (
        f"{kind}_context_budget_exceeded: "
        f"{projected:,} > {budget:,} tokens "
        f"(current={current_tokens:,}, incoming={incoming_tokens:,}, window={window:,})"
    )


@dataclass
class ContextTracker:
    """Cumulative context-window tracker for one Fluent parent session or persistent slot fork."""

    system_tokens: int = 0
    estimated_tokens: int = 0
    tokens_source: str = "estimate"
    context_window: int = DEFAULT_CONTEXT_WINDOW
    window_source: str = "default"
    turn_count: int = 0
    rollover_reason: Optional[str] = None
    rolled_over_from_chat_id: Optional[int] = None
    rolled_over_to_chat_id: Optional[int] = None
    rolled_over_from_fork_id: Optional[str] = None
    fork_rollover_count: int = 0

    def __post_init__(self) -> None:
        if self.estimated_tokens < self.system_tokens:
            self.estimated_tokens = self.system_tokens

    @property
    def current_tokens(self) -> int:
        if self.tokens_source == "usage" and self.estimated_tokens > 0:
            return self.estimated_tokens
        return max(self.system_tokens, self.estimated_tokens)

    @property
    def soft_budget(self) -> int:
        return soft_context_budget(self.context_window)

    @property
    def utilization(self) -> float:
        budget = max(1, self.soft_budget)
        return round(self.current_tokens / budget, 4)

    def set_window(self, window: Optional[int], source: str) -> None:
        win = _pos_int(window)
        if win is None:
            return
        new_prio = _WINDOW_SOURCE_PRIORITY.get(source, 0)
        cur_prio = _WINDOW_SOURCE_PRIORITY.get(self.window_source, 0)
        if new_prio >= cur_prio:
            self.context_window = win
            self.window_source = source

    def projected_tokens(self, incoming_tokens: int) -> int:
        return self.current_tokens + max(0, int(incoming_tokens))

    def should_rollover(self, incoming_tokens: int) -> bool:
        """Return True when prior turns exist and the next turn would cross ``soft_budget``."""
        if self.turn_count <= 0:
            return False
        return self.projected_tokens(incoming_tokens) > self.soft_budget

    def record_turn(
        self,
        *,
        user_text: Optional[str] = None,
        user_chars: Optional[int] = None,
        response_text: Optional[str] = None,
        response_chars: Optional[int] = None,
        image_count: int = 0,
        usage: Any = None,
        context_window: Optional[int] = None,
    ) -> None:
        """Update cumulative context tokens after a completed turn."""
        self.turn_count += 1
        usage_total, usage_window = extract_usage_tokens(usage)
        if usage_window is not None:
            self.set_window(usage_window, "driver")
        elif context_window is not None:
            self.set_window(context_window, "driver")

        if usage_total is not None:
            self.estimated_tokens = usage_total
            self.tokens_source = "usage"
            return

        u_tok = (
            estimate_chars_tokens(user_chars)
            if user_chars is not None
            else estimate_tokens(user_text)
        )
        r_tok = (
            estimate_chars_tokens(response_chars)
            if response_chars is not None
            else estimate_tokens(response_text)
        )
        img_tok = max(0, int(image_count or 0)) * IMAGE_TOKEN_ESTIMATE
        self.estimated_tokens = self.current_tokens + u_tok + r_tok + img_tok + TURN_OVERHEAD_TOKENS
        self.tokens_source = "estimate"

    def snapshot(self) -> Dict[str, Any]:
        """Serialize budget/rollover metadata for Fluent Sessions Inspector."""
        return {
            "context_tokens": self.current_tokens,
            "context_budget": self.soft_budget,
            "context_window": self.context_window,
            "context_utilization": self.utilization,
            "context_tokens_source": self.tokens_source,
            "context_window_source": self.window_source,
            "rollover_reason": self.rollover_reason,
            "rolled_over_from_chat_id": self.rolled_over_from_chat_id,
            "rolled_over_to_chat_id": self.rolled_over_to_chat_id,
            "fork_rollover_count": self.fork_rollover_count,
        }


def estimate_tracker_from_calls(
    system_text: str,
    calls: Sequence[Dict[str, Any]],
    *,
    model_slug: Optional[str] = None,
) -> ContextTracker:
    """Reconstruct a best-effort ``ContextTracker`` for DB-loaded sessions without an in-memory tracker."""
    window, window_source = resolve_context_window_sync(model_slug=model_slug)
    sys_tok = estimate_tokens(system_text)
    tracker = ContextTracker(
        system_tokens=sys_tok,
        estimated_tokens=sys_tok,
        context_window=window,
        window_source=window_source,
    )
    for call in calls:
        if call.get("kind") != "parent":
            continue
        if call.get("status") not in ("completed", "unknown"):
            continue
        reported_win = _pos_int(call.get("context_window"))
        if reported_win is not None:
            tracker.set_window(reported_win, "driver")
        reported_tok = _pos_int(call.get("context_tokens"))
        if reported_tok is not None:
            tracker.turn_count += 1
            tracker.estimated_tokens = reported_tok
            tracker.tokens_source = str(call.get("context_tokens_source") or "estimate")
        else:
            tracker.record_turn(
                user_text=call.get("request_text"),
                response_text=call.get("response_text"),
                image_count=int(call.get("image_count") or 0),
            )
    return tracker


__all__ = [
    "CHARS_PER_TOKEN",
    "CONTEXT_UTILIZATION_RATIO",
    "ContextTracker",
    "DEFAULT_CONTEXT_WINDOW",
    "IMAGE_TOKEN_ESTIMATE",
    "MAX_FLUENT_CONTEXT_BUDGET",
    "TURN_OVERHEAD_TOKENS",
    "estimate_chars_tokens",
    "estimate_tokens",
    "estimate_tracker_from_calls",
    "estimate_turn_input_tokens",
    "extract_usage_tokens",
    "format_rollover_reason",
    "resolve_context_window",
    "resolve_context_window_sync",
    "soft_context_budget",
]
