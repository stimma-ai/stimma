"""In-memory Developer Mode trace recorder for Prompt Improver LLM calls.

Captures standalone prompt enhancement calls (``/api/prompt/improve``,
``/api/prompt/translate``, ``/api/prompt/to-ideogram-json``, and their
in-process invocations from ``prompt_pipeline.py``) scoped per
``(profile_id, scope_key)`` so ToolView's unified LLM Debug Panel can inspect
requests, prompts, responses, timings, provider/model metadata, and errors.
"""
from __future__ import annotations

import itertools
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

_MAX_SCOPES = 64
_MAX_CALLS_PER_SCOPE = 150
_MAX_SCOPE_KEY_LEN = 256

_trace_seq = itertools.count(1)
_trace_store: "OrderedDict[Tuple[str, str], List[Dict[str, Any]]]" = OrderedDict()


def normalize_scope_key(scope_key: Optional[str]) -> str:
    if not scope_key:
        return ""
    cleaned = str(scope_key).strip()
    if len(cleaned) > _MAX_SCOPE_KEY_LEN:
        cleaned = cleaned[:_MAX_SCOPE_KEY_LEN]
    return cleaned


def _profile(profile_id: Optional[str] = None) -> str:
    if profile_id:
        return profile_id
    try:
        from core.profile_context import get_current_profile

        return get_current_profile() or "default"
    except Exception:  # noqa: BLE001
        return "default"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _clip(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    try:
        from prompt_programs.session import _clip_trace_text

        return _clip_trace_text(text)
    except Exception:  # noqa: BLE001
        s = str(text)
        return s if len(s) <= 24_000 else s[:24_000] + "\n… [truncated]"


def extract_llm_meta(llm_config: Any) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return ``(driver, provider, model)`` from a resolved ``LLMConfig`` (or dict)."""
    if llm_config is None:
        return None, None, None

    def _get(name: str) -> Any:
        if isinstance(llm_config, dict):
            return llm_config.get(name)
        return getattr(llm_config, name, None)

    model = _get("model") or _get("model_route_id") or None
    provider_kind = _get("provider_kind") or _get("provider") or None
    url = str(_get("url") or _get("base_url") or "").strip()

    driver: Optional[str] = _get("driver") or provider_kind
    provider: Optional[str] = provider_kind

    if url:
        low = url.lower()
        if low.startswith("claude://"):
            driver = driver or "claude"
            provider = provider or "claude"
        elif low.startswith("antigravity://"):
            driver = driver or "antigravity"
            provider = provider or "antigravity"
        else:
            cloud_base = ""
            try:
                from config import get_settings

                cloud_base = (get_settings().cloud.base_url or "").rstrip("/")
            except Exception:  # noqa: BLE001
                cloud_base = ""
            if cloud_base and url.startswith(cloud_base):
                driver = driver or "stimma_cloud"
                provider = provider or "stimma_cloud"
            elif not driver:
                parsed = urlparse(url)
                host = parsed.netloc or parsed.path or "endpoint"
                driver = "endpoint"
                provider = host

    return driver, provider, str(model) if model else None


def is_developer_mode_enabled() -> bool:
    """Return True when Developer Mode is enabled in global settings."""
    try:
        from config import get_settings

        return bool(get_settings().developer_mode)
    except Exception:  # noqa: BLE001
        return False


def require_developer_mode() -> None:
    """Raise HTTP 403 unless Developer Mode is enabled in global settings."""
    if not is_developer_mode_enabled():
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="Developer mode is required")


def start_call(
    *,
    scope_key: Optional[str],
    op: str,
    label: str,
    mode: Optional[str] = None,
    level: Optional[str] = None,
    target_language: Optional[str] = None,
    target_model: Optional[str] = None,
    attempt: int = 1,
    llm_config: Any = None,
    system_prompt: Optional[str] = None,
    input_prompt: Optional[str] = None,
    request_text: Optional[str] = None,
    image_count: int = 0,
    profile_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], float]:
    """Record the start of a Prompt Improver LLM call and return ``(entry, started_mono)``.

    Returns ``(None, started_mono)`` when Developer Mode is disabled so prompts
    and responses are not captured in memory while the inspector is off.
    """
    started_mono = time.monotonic()
    if not is_developer_mode_enabled():
        return None, started_mono
    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key)
    driver, provider, model = extract_llm_meta(llm_config)
    seq = next(_trace_seq)
    entry: Dict[str, Any] = {
        "call_id": f"imp-{seq}-{uuid.uuid4().hex[:8]}",
        "seq": seq,
        "op": op,
        "label": label,
        "mode": mode,
        "level": level,
        "target_language": target_language,
        "target_model": target_model,
        "status": "running",
        "attempt": attempt,
        "driver": driver,
        "provider": provider,
        "model": model,
        "system_prompt": _clip(system_prompt),
        "input_prompt": _clip(input_prompt),
        "request_text": _clip(request_text),
        "image_count": int(image_count or 0),
        "response_text": None,
        "raw_response_text": None,
        "error": None,
        "error_code": None,
        "started_at": _now_iso(),
        "ended_at": None,
        "duration_ms": None,
    }
    key = (pid, cleaned)
    bucket = _trace_store.get(key)
    if bucket is None:
        bucket = []
        _trace_store[key] = bucket
    else:
        _trace_store.move_to_end(key)
    bucket.append(entry)
    if len(bucket) > _MAX_CALLS_PER_SCOPE:
        del bucket[:-_MAX_CALLS_PER_SCOPE]
    while len(_trace_store) > _MAX_SCOPES:
        _trace_store.popitem(last=False)
    return entry, started_mono


def finish_call(
    entry: Optional[Dict[str, Any]],
    started_mono: float,
    *,
    status: str,
    response_text: Optional[str] = None,
    raw_response_text: Optional[str] = None,
    error: Optional[str] = None,
    error_code: Optional[str] = None,
) -> None:
    """Finalize an in-flight Prompt Improver trace entry."""
    if entry is None:
        return
    entry["status"] = status
    entry["ended_at"] = _now_iso()
    entry["duration_ms"] = max(0, int((time.monotonic() - started_mono) * 1000))
    if not is_developer_mode_enabled():
        return
    if response_text is not None:
        entry["response_text"] = _clip(response_text)
    if raw_response_text is not None and raw_response_text != response_text:
        entry["raw_response_text"] = _clip(raw_response_text)
    if error is not None:
        entry["error"] = _clip(error)
    if error_code is not None:
        entry["error_code"] = error_code


def inspect_scope(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """Read-only inspection of Prompt Improver calls recorded for ``(profile_id, scope_key)``."""
    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return {
            "scope_key": "",
            "profile_id": pid,
            "total_count": 0,
            "error_count": 0,
            "running_count": 0,
            "calls": [],
        }
    cap = max(1, min(int(limit), _MAX_CALLS_PER_SCOPE))
    bucket = _trace_store.get((pid, cleaned), ())
    # Newest first so the most recent generation's improver call is immediately at the top.
    entries = [dict(e) for e in reversed(bucket)][:cap]
    error_count = sum(1 for e in entries if e.get("status") in ("error", "timeout"))
    running_count = sum(1 for e in entries if e.get("status") == "running")
    return {
        "scope_key": cleaned,
        "profile_id": pid,
        "total_count": len(entries),
        "error_count": error_count,
        "running_count": running_count,
        "calls": entries,
    }


def reset() -> None:
    """Tests: clear all recorded Prompt Improver traces."""
    _trace_store.clear()
