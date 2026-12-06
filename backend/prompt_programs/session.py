"""The Fluent prompt session: a scoped chat of kind ``fluent``, one per tool tab.

Unlike ``tool_screen`` (the user-facing prompt-assistant chat with editor tools),
``fluent`` is a headless, tool-free scoped chat owned by the Fluent and
ToolView generation pipeline:

- **Parent session** (``ask_parent``): sequential, context-bearing turns for one
  tool tab — prompt/slot reading, edit checks, minors age reading, input-image
  role classification, non-deterministic element resolution, and editor
  suggestions. Each turn runs in the same scoped chat so the model sees the
  tab's prompt edits and context continuously.
- **Throwaway forks** (``ask_forked``): parallel, isolated single-turn forks off
  the parent chat (``scoped.run_forked_turn``) for slot variant writers and
  per-image prompt finalize (improve / translate / Ideogram JSON). Forks inherit
  the parent's system prompt and conversation prefix (preserving provider KV
  caches) without mutating the parent history, and are discarded when done.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from agent_runtime import scoped
from core.logging import get_logger

log = get_logger(__name__)

KIND = "fluent"
PARENT_TIMEOUT_SECONDS = 120.0
FORK_TIMEOUT_SECONDS = 180.0

SYSTEM_PROMPT = (
    "You are Stimma's Fluent prompt-session assistant for one tool tab. "
    "Across turns in this session, you read prompts and their variable <slot> parts, "
    "check how edits affect slots, classify input-image roles (change vs reference), "
    "resolve attached elements, suggest prompt improvements, and spawn isolated forks "
    "to write slot variants or finalize individual generation prompts. "
    "Always follow the specific task instructions and exact output format given in each message. "
    "Return ONLY the requested output (JSON, JSONL, or prompt text) with no extra commentary."
)

SEED = (
    "We've been working on this tool tab's prompt in this Fluent session. "
    "That earlier session isn't available anymore, so follow the task instructions in the message below."
)


def system_prompt() -> str:
    return SYSTEM_PROMPT


scoped.register(scoped.Kind(
    name=KIND,
    role="tool_assistant",
    system_prompt=system_prompt,
    client_tools=(),
    read_only=frozenset(),
    context=None,
    seed=SEED,
    thinking=False,
    max_steps=1,
    correlation="prompt-program",
    abort_on_end=True,
))


# Per-(profile_id, scope_key) serialization lock for parent turns (forked turns run in parallel).
_parent_locks: Dict[Tuple[str, str], asyncio.Lock] = {}

# Per-(profile_id, scope_key, session_id) in-memory session caches (cleared on end_session / chat rollover / reset):
# - input roles classified by the parent chat for (norm_prompt, norm_instructions, count)
# - session-local reader & ages caches so polls never re-ask inside the same session while
#   still bypassing cross-session global disk caches and isolating rolled-over chats.
_input_roles: Dict[Tuple[str, str, str], Dict[Tuple[str, str, int], List[Any]]] = {}
_reader_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_ages_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_session_epochs: Dict[Tuple[str, str], int] = {}
_teardown_epochs: Dict[Tuple[str, str], int] = {}
_state_version: Dict[Tuple[str, str], int] = {}
_ending_count: Dict[Tuple[str, str], int] = {}
_last_chat_id: Dict[Tuple[str, str], Any] = {}
_fenced_chat_ids: Dict[Tuple[str, str], set] = {}
_recovery_locks: Dict[Tuple[str, str], asyncio.Lock] = {}


class StaleSessionError(Exception):
    """Raised when background work bound to an earlier Fluent chat runs after rollover."""


def _is_fenced(key: Tuple[str, str], chat_id: Any) -> bool:
    if chat_id is None:
        return False
    fenced = _fenced_chat_ids.get(key)
    return bool(fenced and chat_id in fenced)


def _fence_chat_id(key: Tuple[str, str], chat_id: Any) -> None:
    if chat_id is not None:
        _fenced_chat_ids.setdefault(key, set()).add(chat_id)


def _profile(profile_id: Optional[str]) -> str:
    if profile_id:
        return profile_id
    from core.profile_context import get_current_profile
    return get_current_profile()


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def normalize_scope_key(scope_key: Optional[str]) -> Optional[str]:
    if not isinstance(scope_key, str):
        return None
    cleaned = scope_key.strip()
    return cleaned or None


def _scope_lock(profile_id: str, scope_key: str) -> asyncio.Lock:
    key = (profile_id, scope_key)
    lock = _parent_locks.get(key)
    if lock is None:
        lock = _parent_locks[key] = asyncio.Lock()
    return lock


def _observe_chat_id(pid: str, scope_key: str, chat_id: Any) -> None:
    """Clear in-memory caches if the live scoped chat rolled over or disappeared (e.g. idle sweep)."""
    key = (pid, scope_key)
    if _is_fenced(key, chat_id):
        return
    prev = _last_chat_id.get(key)
    if chat_id is None:
        if prev is not None:
            clear_scope_state(scope_key, profile_id=pid)
        return
    if prev is not None and prev != chat_id:
        clear_scope_state(scope_key, profile_id=pid)
    if prev != chat_id:
        _state_version[key] = _state_version.get(key, 0) + 1
    _last_chat_id[key] = chat_id


def _is_session_current_sync(pid: str, scope_key: str, session_id: Optional[str]) -> bool:
    if not session_id:
        return True
    if session_id.startswith("ended:"):
        return False
    key = (pid, scope_key)
    if _ending_count.get(key, 0) > 0:
        return False
    if session_id.startswith("chat:"):
        fenced = _fenced_chat_ids.get(key)
        if fenced and any(f"chat:{cid}" == session_id for cid in fenced):
            return False
        last = _last_chat_id.get(key)
        return last is not None and f"chat:{last}" == session_id
    if session_id.startswith(("mem:", "none:")):
        epoch = _session_epochs.get(key, 0)
        return session_id.endswith(f":{epoch}")
    return True


def is_session_live_sync(
    scope_key: str,
    session_id: Optional[str],
    *,
    profile_id: Optional[str] = None,
) -> bool:
    """Synchronous in-memory check that ``session_id`` has not ended or rolled over."""
    if not session_id:
        return True
    return _is_session_current_sync(_profile(profile_id), scope_key, session_id)


def scope_epoch(scope_key: str, *, profile_id: Optional[str] = None) -> int:
    """Monotonic counter incremented whenever ``scope_key`` is ended or rolls over."""
    return _session_epochs.get((_profile(profile_id), scope_key), 0)


def scope_generation(scope_key: str, *, profile_id: Optional[str] = None) -> Tuple[int, int]:
    """Synchronous generation tuple that advances on any Fluent teardown (``end_session`` or idle sweep)."""
    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return (0, 0)
    return (
        _teardown_epochs.get((pid, cleaned), 0),
        scoped._scope_end_revs.get((pid, KIND, cleaned), 0),
    )


def is_ending(scope_key: str, *, profile_id: Optional[str] = None) -> bool:
    """Return True while ``end_session`` teardown is actively running for ``scope_key``."""
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return False
    return _ending_count.get((_profile(profile_id), cleaned), 0) > 0


async def _open_unfenced_chat(
    pid: str,
    scope_key: str,
    project_id: Optional[int],
) -> Optional[int]:
    """Open or reuse a live Fluent chat, never returning a chat ID fenced by an earlier ``/end``.

    If a previous ``end_session`` hit ``scoped.StillRunning``, retry ``scoped.end`` on that
    fenced chat before opening a replacement. Returns ``None`` while the fenced chat still
    refuses to stop, and raises :class:`scoped.ScopeEnded` if teardown overlaps the fence
    lookup or recovery so no orphaned replacement chat is created.
    """
    key = (pid, scope_key)
    rev_key = (pid, KIND, scope_key)
    if _ending_count.get(key, 0) > 0:
        raise scoped.ScopeEnded(f"fluent scope {scope_key!r} is ending before open")
    start_teardown = _teardown_epochs.get(key, 0)
    start_end_rev = scoped._scope_end_revs.get(rev_key, 0)
    fenced = _fenced_chat_ids.get(key)
    if fenced:
        recovery_lock = _recovery_locks.setdefault(key, asyncio.Lock())
        async with recovery_lock:
            if (
                _ending_count.get(key, 0) > 0
                or _teardown_epochs.get(key, 0) != start_teardown
                or scoped._scope_end_revs.get(rev_key, 0) != start_end_rev
            ):
                raise scoped.ScopeEnded(f"fluent scope {scope_key!r} ended waiting for recovery")
            existing = await scoped.chat_for(pid, KIND, scope_key)
            if (
                _ending_count.get(key, 0) > 0
                or _teardown_epochs.get(key, 0) != start_teardown
                or scoped._scope_end_revs.get(rev_key, 0) != start_end_rev
            ):
                raise scoped.ScopeEnded(f"fluent scope {scope_key!r} ended during fence lookup")
            if existing is not None and existing in fenced:
                token = (pid, existing)
                scoped._recovering_chats.add(token)
                try:
                    await scoped.end(pid, existing)
                except scoped.StillRunning:
                    return None
                finally:
                    scoped._recovering_chats.discard(token)
                if (
                    _ending_count.get(key, 0) > 0
                    or _teardown_epochs.get(key, 0) != start_teardown
                    or scoped._scope_end_revs.get(rev_key, 0) != start_end_rev
                ):
                    raise scoped.ScopeEnded(f"fluent scope {scope_key!r} ended during fence recovery")
    chat_id = await scoped.open_chat(pid, KIND, scope_key, project_id=project_id)
    if _is_fenced(key, chat_id):
        return None
    if (
        _ending_count.get(key, 0) > 0
        or _teardown_epochs.get(key, 0) != start_teardown
        or scoped._scope_end_revs.get(rev_key, 0) != start_end_rev
    ):
        raise scoped.ScopeEnded(f"fluent scope {scope_key!r} ended while opening")
    return chat_id


async def live_session_id(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    create: bool = False,
) -> str:
    """Stable identity of the current live ``fluent`` scoped chat for ``scope_key``.

    Backed by the live DB ``Chat.id`` so ending/reopening a tab scope (or an idle
    sweep) produces a new identity and never carries disk-cached slot readings from
    an ended session into a fresh one. Falls back to an in-memory epoch counter
    when no database is attached (unit tests).
    """
    pid = _profile(profile_id)
    key = (pid, scope_key)
    rev_key = (pid, KIND, scope_key)
    if create:
        if _ending_count.get(key, 0) > 0:
            return f"none:{_session_epochs.get(key, 0)}"
        pre_teardown = _teardown_epochs.get(key, 0)
        pre_end_rev = scoped._scope_end_revs.get(rev_key, 0)
        try:
            chat_id = await _open_unfenced_chat(pid, scope_key, project_id)
        except scoped.ScopeEnded:
            return f"none:{_session_epochs.get(key, 0)}"
        except Exception:
            epoch = _session_epochs.get(key, 0)
            return f"mem:{epoch}"
        if (
            _ending_count.get(key, 0) > 0
            or _teardown_epochs.get(key, 0) != pre_teardown
            or scoped._scope_end_revs.get(rev_key, 0) != pre_end_rev
        ):
            return f"none:{_session_epochs.get(key, 0)}"
        if chat_id is not None and not _is_fenced(key, chat_id):
            _observe_chat_id(pid, scope_key, chat_id)
            return f"chat:{chat_id}"
        return f"none:{_session_epochs.get(key, 0)}"

    while True:
        if _ending_count.get(key, 0) > 0:
            return f"none:{_session_epochs.get(key, 0)}"
        pre_epoch = _session_epochs.get(key, 0)
        pre_ver = _state_version.get(key, 0)
        try:
            chat_id = await scoped.chat_for(pid, KIND, scope_key)
        except Exception:
            epoch = _session_epochs.get(key, 0)
            return f"mem:{epoch}"
        if _ending_count.get(key, 0) > 0:
            return f"none:{_session_epochs.get(key, 0)}"
        if chat_id is None or _is_fenced(key, chat_id):
            if chat_id is None and _state_version.get(key, 0) == pre_ver:
                _observe_chat_id(pid, scope_key, None)
            return f"none:{_session_epochs.get(key, 0)}"
        if _session_epochs.get(key, 0) != pre_epoch:
            continue
        _observe_chat_id(pid, scope_key, chat_id)
        return f"chat:{chat_id}"


async def is_session_live(
    scope_key: str,
    session_id: Optional[str],
    *,
    profile_id: Optional[str] = None,
) -> bool:
    """Return True when ``session_id`` still matches the current live Fluent chat."""
    if not session_id:
        return True
    if session_id.startswith("ended:"):
        return False
    return (await live_session_id(scope_key, profile_id=profile_id, create=False)) == session_id


class SessionCache:
    """In-memory NarrowCache-compatible store scoped to a single Fluent session.

    Avoids cross-session global disk caches for context-dependent parent steps
    while keeping repeated polls inside the same session instant.
    """

    def __init__(
        self,
        bucket: Dict[str, Any],
        tag: str,
        *,
        is_writable: Optional[Callable[[], bool]] = None,
    ):
        self._bucket = bucket
        self.root = tag
        self._is_writable = is_writable

    def get_raw(self, key: str) -> Any:
        return self._bucket.get(key)

    def put_raw(self, key: str, value: Any) -> None:
        if self._is_writable is not None and not self._is_writable():
            return
        self._bucket[key] = value


def reader_cache(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> SessionCache:
    pid = _profile(profile_id)
    sid = session_id or ""
    if session_id and not _is_session_current_sync(pid, scope_key, session_id):
        return SessionCache({}, f"fluent-reader:{pid}:{scope_key}:{sid}", is_writable=lambda: False)
    bucket = _reader_cache.setdefault((pid, scope_key, sid), {})
    writable = (lambda: _is_session_current_sync(pid, scope_key, session_id)) if session_id else None
    return SessionCache(bucket, f"fluent-reader:{pid}:{scope_key}:{sid}", is_writable=writable)


def ages_cache(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> SessionCache:
    pid = _profile(profile_id)
    sid = session_id or ""
    if session_id and not _is_session_current_sync(pid, scope_key, session_id):
        return SessionCache({}, f"fluent-ages:{pid}:{scope_key}:{sid}", is_writable=lambda: False)
    bucket = _ages_cache.setdefault((pid, scope_key, sid), {})
    writable = (lambda: _is_session_current_sync(pid, scope_key, session_id)) if session_id else None
    return SessionCache(bucket, f"fluent-ages:{pid}:{scope_key}:{sid}", is_writable=writable)


def record_input_roles(
    scope_key: str,
    prompt: str,
    count: int,
    roles: Sequence[Any],
    *,
    profile_id: Optional[str] = None,
    instructions: Optional[str] = None,
    session_id: Optional[str] = None,
) -> None:
    if count <= 0 or not roles:
        return
    pid = _profile(profile_id)
    if session_id and not _is_session_current_sync(pid, scope_key, session_id):
        return
    bucket = _input_roles.setdefault((pid, scope_key, session_id or ""), {})
    key = (_norm(prompt), _norm(instructions), int(count))
    bucket[key] = list(roles)


def get_input_roles(
    scope_key: str,
    prompt: str,
    count: int,
    *,
    profile_id: Optional[str] = None,
    instructions: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[List[Any]]:
    if count <= 0:
        return None
    pid = _profile(profile_id)
    if session_id and not _is_session_current_sync(pid, scope_key, session_id):
        return None
    bucket = _input_roles.get((pid, scope_key, session_id or ""))
    if not bucket:
        return None
    hit = bucket.get((_norm(prompt), _norm(instructions), int(count)))
    if hit is not None:
        return list(hit)
    if instructions:
        return None
    return None


def clear_scope_state(scope_key: str, *, profile_id: Optional[str] = None) -> None:
    pid = _profile(profile_id)
    key = (pid, scope_key)
    for store in (_input_roles, _reader_cache, _ages_cache):
        for k in [entry for entry in store if entry[:2] == key]:
            store.pop(k, None)
    _last_chat_id.pop(key, None)
    _parent_locks.pop(key, None)
    _session_epochs[key] = _session_epochs.get(key, 0) + 1
    _state_version[key] = _state_version.get(key, 0) + 1


def _format_turn_text(messages: Sequence[Dict[str, Any]]) -> Tuple[str, List[dict]]:
    from agent_runtime.small_calls import render

    rendered = render(list(messages))
    if rendered.system:
        text = f"[Task Instructions]\n{rendered.system}\n\n{rendered.text}".strip()
    else:
        text = rendered.text
    return text, list(rendered.images)


def _raise_turn_error(exc: scoped.TurnFailed) -> None:
    from agent_runtime import errors
    from agent_runtime.small_calls import PlanCallError
    from llm_resolver import LLMNotConfiguredError, LLMUnavailableError

    res = exc.result
    code = res.error_code or "llm_unavailable"
    msg = res.error or f"Fluent session turn failed ({res.outcome})."
    if code in ("timeout", "timed_out") or res.outcome == "timeout":
        raise asyncio.TimeoutError(msg) from None
    if code in ("llm_not_configured", "not_configured"):
        raise LLMNotConfiguredError(msg) from None
    if code in ("plan_limit", "signed_out", "llm_plan_not_ready", "model_unavailable",
                "harness_unsafe", "harness_outdated", "chatgpt_rate_limited", "harness_error"):
        raise PlanCallError(errors.TurnError(error_type=code, message=msg)) from None
    raise LLMUnavailableError(msg, code=code) from None


async def ask_parent(
    scope_key: str,
    messages: Sequence[Dict[str, Any]],
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = PARENT_TIMEOUT_SECONDS,
    expected_session_id: Optional[str] = None,
) -> str:
    """Run one sequential turn in the tab's parent ``fluent`` scoped chat."""
    pid = _profile(profile_id)
    key = (pid, scope_key)
    text, _images = _format_turn_text(messages)
    lock = _scope_lock(pid, scope_key)
    async with lock:
        if expected_session_id:
            live = await live_session_id(scope_key, profile_id=pid, create=False)
            if live != expected_session_id:
                raise StaleSessionError(
                    f"Fluent session {scope_key!r} rolled over ({expected_session_id} -> {live})"
                )
        if expected_session_id:
            if not _is_session_current_sync(pid, scope_key, expected_session_id):
                raise StaleSessionError(
                    f"Fluent session {scope_key!r} is no longer {expected_session_id}"
                )
            pre_ver = _state_version.get(key, 0)
            chat_id = await scoped.chat_for(pid, KIND, scope_key)
            if (
                _ending_count.get(key, 0) > 0
                or _state_version.get(key, 0) != pre_ver
                or chat_id is None
                or _is_fenced(key, chat_id)
                or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
            ):
                raise StaleSessionError(
                    f"Fluent session {scope_key!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
                )
            _observe_chat_id(pid, scope_key, chat_id)
        else:
            try:
                chat_id = await _open_unfenced_chat(pid, scope_key, project_id)
            except scoped.ScopeEnded as exc:
                raise StaleSessionError(
                    f"Fluent session {scope_key!r} ended before parent turn could open"
                ) from exc
            if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
                raise StaleSessionError(
                    f"Fluent session {scope_key!r} is ending before parent turn"
                )
            _observe_chat_id(pid, scope_key, chat_id)
        try:
            result = await scoped.run_turn(pid, chat_id, text, timeout=timeout)
        except LookupError as exc:
            raise StaleSessionError(
                f"Fluent session {scope_key!r} parent chat {chat_id} ended before turn execution"
            ) from exc
        except scoped.TurnFailed as exc:
            _raise_turn_error(exc)
        return result.text


async def ask_forked(
    scope_key: str,
    messages: Sequence[Dict[str, Any]],
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = FORK_TIMEOUT_SECONDS,
    system_prompt_override: Optional[str] = None,
    expected_session_id: Optional[str] = None,
) -> str:
    """Run an isolated, ephemeral single-turn fork off the tab's ``fluent`` parent chat.

    By default ``system_prompt_override`` is ``None`` so the fork inherits the
    parent chat's system prompt and KV cache prefix while receiving the
    task-specific instructions in its turn prompt.
    """
    pid = _profile(profile_id)
    key = (pid, scope_key)
    text, images = _format_turn_text(messages)
    if expected_session_id:
        if not _is_session_current_sync(pid, scope_key, expected_session_id):
            raise StaleSessionError(
                f"Fluent session {scope_key!r} is no longer {expected_session_id}"
            )
        pre_ver = _state_version.get(key, 0)
        chat_id = await scoped.chat_for(pid, KIND, scope_key)
        if (
            _ending_count.get(key, 0) > 0
            or _state_version.get(key, 0) != pre_ver
            or chat_id is None
            or _is_fenced(key, chat_id)
            or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
        ):
            raise StaleSessionError(
                f"Fluent session {scope_key!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
            )
        _observe_chat_id(pid, scope_key, chat_id)
    else:
        try:
            chat_id = await _open_unfenced_chat(pid, scope_key, project_id)
        except scoped.ScopeEnded as exc:
            raise StaleSessionError(
                f"Fluent session {scope_key!r} ended before fork turn could open"
            ) from exc
        if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
            raise StaleSessionError(
                f"Fluent session {scope_key!r} is ending before fork turn"
            )
        _observe_chat_id(pid, scope_key, chat_id)
    try:
        result = await scoped.run_forked_turn(
            pid,
            chat_id,
            text,
            images=images or None,
            system_prompt=system_prompt_override,
            thinking=False,
            max_steps=1,
            timeout=timeout,
        )
    except LookupError as exc:
        raise StaleSessionError(
            f"Fluent session {scope_key!r} parent chat {chat_id} ended before fork execution"
        ) from exc
    except scoped.TurnFailed as exc:
        _raise_turn_error(exc)
    return result.text


def parent_ask(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Callable[..., Any]:
    """Return an ``Ask``-compatible callable routed to ``ask_parent``."""
    async def _ask(messages: Sequence[Dict[str, Any]], project_id: Optional[int] = None,
                   max_tokens: int = 1500, **_kwargs: Any) -> str:
        kwargs: Dict[str, Any] = {
            "profile_id": profile_id,
            "project_id": project_id,
        }
        if session_id is not None:
            kwargs["expected_session_id"] = session_id
        return await ask_parent(scope_key, messages, **kwargs)
    return _ask


def forked_ask(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Callable[..., Any]:
    """Return an ``Ask``-compatible callable routed to ``ask_forked``."""
    async def _ask(messages: Sequence[Dict[str, Any]], project_id: Optional[int] = None,
                   max_tokens: int = 1500, **_kwargs: Any) -> str:
        kwargs: Dict[str, Any] = {
            "profile_id": profile_id,
            "project_id": project_id,
        }
        if session_id is not None:
            kwargs["expected_session_id"] = session_id
        return await ask_forked(scope_key, messages, **kwargs)
    return _ask


async def end_session(scope_key: str, *, profile_id: Optional[str] = None) -> bool:
    """End the tab's ``fluent`` scoped chat and clear its in-memory session state."""
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return False
    pid = _profile(profile_id)
    key = (pid, cleaned)
    _ending_count[key] = _ending_count.get(key, 0) + 1
    _teardown_epochs[key] = _teardown_epochs.get(key, 0) + 1
    _fence_chat_id(key, _last_chat_id.get(key))
    clear_scope_state(cleaned, profile_id=pid)
    try:
        return await scoped.end_key(pid, KIND, cleaned)
    except scoped.StillRunning as exc:
        if exc.args:
            _fence_chat_id(key, exc.args[0])
        log.warning("fluent scoped chat still running on end; sweep will clean up", scope_key=cleaned)
        return False
    finally:
        _teardown_epochs[key] = _teardown_epochs.get(key, 0) + 1
        remaining = _ending_count.get(key, 0) - 1
        if remaining <= 0:
            _ending_count.pop(key, None)
        else:
            _ending_count[key] = remaining
        if _last_chat_id.get(key) is None:
            _session_epochs[key] = _session_epochs.get(key, 0) + 1
            _state_version[key] = _state_version.get(key, 0) + 1


def reset() -> None:
    """Tests: forget in-memory session state and locks."""
    _parent_locks.clear()
    _input_roles.clear()
    _reader_cache.clear()
    _ages_cache.clear()
    _session_epochs.clear()
    _teardown_epochs.clear()
    _state_version.clear()
    _ending_count.clear()
    _last_chat_id.clear()
    _fenced_chat_ids.clear()
    _recovery_locks.clear()


__all__ = [
    "KIND",
    "SEED",
    "SYSTEM_PROMPT",
    "SessionCache",
    "StaleSessionError",
    "ages_cache",
    "ask_forked",
    "ask_parent",
    "clear_scope_state",
    "end_session",
    "forked_ask",
    "get_input_roles",
    "is_ending",
    "is_session_live",
    "is_session_live_sync",
    "live_session_id",
    "normalize_scope_key",
    "parent_ask",
    "reader_cache",
    "record_input_roles",
    "reset",
    "scope_epoch",
    "scope_generation",
    "system_prompt",
]
