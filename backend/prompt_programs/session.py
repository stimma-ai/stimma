"""The Fluent prompt session: a scoped chat of kind ``fluent``, one per tool tab.

Unlike ``tool_screen`` (the user-facing prompt-assistant chat with editor tools),
``fluent`` is a headless, tool-free scoped chat owned by the Fluent pipeline:

- **Parent session** (``ask_parent``): one unified conversational thread per tool
  tab carrying the shared coding-agent system prompt + vocabulary catalog. Turn 1
  parses the full template (slots, lists, ages, suggestions) in a single turn;
  Turn 2+ applies map-shaped deltas on edits, and custom "Add Variety" lookups
  run as quick follow-ups on the same parent.
- **Persistent per-slot forks** (``stream_slot_fork``): forked once natively off
  the parent chat (``include_parent_history=True``, inheriting the exact parent
  system prompt for prefix KV-cache reuse) after the parent's parse turn finishes.
  Turn 1 streams the full initial batch of variants in one turn; Turn 2+ ("More"
  / top-up) resumes the exact same forked thread without spawning new forks.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import itertools
import json
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from agent_runtime import scoped
from core.logging import get_logger
from prompt_programs import context_budget

log = get_logger(__name__)

KIND = "fluent"
PARENT_TIMEOUT_SECONDS = 120.0
FORK_TIMEOUT_SECONDS = 180.0
_MAX_TRACE_SCOPES = 100
_MAX_TRACE_CALLS_PER_SCOPE = 300
_MAX_TRACE_TEXT_CHARS = 64_000
_MAX_TRACKER_SESSIONS = 400

SYSTEM_PROMPT = (
    "You're helping me author and iterate on a Fluent prompt program in Stimma. "
    "Follow the template specification and output schema requested in each turn."
)

SEED = (
    "We've been working together on my Fluent prompt template in this workspace. "
    "Our earlier thread isn't available anymore, so please follow the specification above "
    "and handle my latest message below."
)


def system_prompt(profile_id: Optional[str] = None) -> str:
    """The workspace prompt with the profile's vocabulary (default: the profile in context)."""
    from prompt_programs.unified_parse import unified_system_prompt
    if profile_id is None:
        return unified_system_prompt()
    from core.profile_context import ProfileScope
    with ProfileScope(profile_id):
        return unified_system_prompt()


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
    temperature=0.2,
))


# Per-(profile_id, scope_key) serialization lock for parent turns (forked turns run in parallel).
_parent_locks: Dict[Tuple[str, str], asyncio.Lock] = {}

# Per-(profile_id, scope_key, session_id) in-memory session caches (cleared on end_session / chat rollover / reset):
# - input roles classified for (norm_prompt, norm_instructions, count)
# - session-local reader & ages caches populated by unified_parse so polls never re-ask inside
#   the same session while isolating rolled-over chats
# - unified ParseState (stable slot/list IDs, delta readings, suggest cache, single-flight coalescing)
# - persistent per-slot writer forks (1 fork per pool_key, resumed on "More" / top-up)
_input_roles: Dict[Tuple[str, str, str], Dict[Tuple[str, str, int], List[Any]]] = {}
_reader_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_ages_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_parse_states: Dict[Tuple[str, str, str], Any] = {}
_slot_forks: Dict[Tuple[str, str, str], Dict[str, Dict[str, Any]]] = {}
_session_epochs: Dict[Tuple[str, str], int] = {}
_teardown_epochs: Dict[Tuple[str, str], int] = {}
_state_version: Dict[Tuple[str, str], int] = {}
_ending_count: Dict[Tuple[str, str], int] = {}
_last_chat_id: Dict[Tuple[str, str], Any] = {}
_fenced_chat_ids: Dict[Tuple[str, str], set] = {}
_recovery_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
_suggest_tasks: Dict[Tuple[str, str], asyncio.Task] = {}
_suggest_task_chat: Dict[asyncio.Task, Any] = {}
_canceled_suggest_tasks: set = set()
_current_suggest_task: contextvars.ContextVar[Optional[asyncio.Task]] = contextvars.ContextVar(
    "fluent_session_suggest_task", default=None,
)

# Bounded per-(profile_id, scope_key) in-memory call trace for Developer Mode inspection.
# Deliberately NOT cleared by end_session / clear_scope_state so ended sessions and their
# forks remain visible alongside the new live session. Cleared by reset() in tests.
_trace_store: "OrderedDict[Tuple[str, str], List[Dict[str, Any]]]" = OrderedDict()
_trace_seq = itertools.count(1)
_current_trace_meta: contextvars.ContextVar[Optional[Tuple[str, Optional[str]]]] = contextvars.ContextVar(
    "fluent_session_trace_meta", default=None,
)

# Bounded per-(profile_id, scope_key, chat_id) context-window token trackers (kept across
# end_session / rollover so Inspector displays ended sessions' tokens & rollover reasons).
_parent_trackers: "OrderedDict[Tuple[str, str, int], context_budget.ContextTracker]" = OrderedDict()
# Budget-rollover forwarding map: (pid, scope_key, old_sid) -> new_sid (cleared on user end_session).
_rollover_forward: Dict[Tuple[str, str, str], str] = {}
# Pending fork rollover metadata: (pid, scope_key, sid, pool_key) -> {"from_fork_id", "reason"}.
_pending_fork_rollover: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
# Model identity bound to each live Fluent chat: (pid, scope_key, chat_id) -> identity string.
# If the resolved Fast/tool_assistant model changes mid-session, we retire the old chat and start
# fresh instead of porting conversation history across models/providers.
_session_model_id: Dict[Tuple[str, str, int], str] = {}
# Chats explicitly verified by live_session_id(create=True) (or created by rollover) in this
# process, separate from _last_chat_id so read-only create=False lookups never bypass the
# post-restart prior-turns check.
_verified_chats: set[Tuple[str, str, int]] = set()


class StaleSessionError(Exception):
    """Raised when background work bound to an earlier Fluent chat runs after rollover."""


@contextlib.contextmanager
def trace_call(op: str, label: Optional[str] = None) -> Iterator[None]:
    """Attach an operation name and human label to Fluent session calls in this async context."""
    token = _current_trace_meta.set((op, label))
    try:
        yield
    finally:
        _current_trace_meta.reset(token)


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
            clear_scope_state(scope_key, profile_id=pid, retired_chat_id=prev)
        return
    if prev is not None and prev != chat_id:
        clear_scope_state(scope_key, profile_id=pid, retired_chat_id=prev, new_chat_id=chat_id)
    if prev != chat_id:
        _state_version[key] = _state_version.get(key, 0) + 1
    _last_chat_id[key] = chat_id
    cur_suggest = _current_suggest_task.get()
    if cur_suggest is not None and _suggest_tasks.get(key) is cur_suggest:
        _suggest_task_chat[cur_suggest] = chat_id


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


async def _chat_has_prior_turns(pid: str, chat_id: int) -> bool:
    """Return True if ``chat_id`` already has persisted top-level user turns in SQLite."""
    try:
        from sqlalchemy import func, select
        from database import ChatItem
        from database_registry import get_database_registry

        db = get_database_registry().get_database(pid)
        async with db.async_session_maker() as db_sess:
            count = int(
                await db_sess.scalar(
                    select(func.count(ChatItem.id)).where(
                        ChatItem.chat_id == chat_id,
                        ChatItem.parent_item_id.is_(None),
                        ChatItem.item_type == "user_message",
                    )
                )
                or 0
            )
            return count > 0
    except Exception:
        return False


async def _current_model_identity(pid: str, project_id: Optional[int]) -> Optional[str]:
    """Stable identity of the currently resolved ``tool_assistant`` (Fast) route, or None if unavailable."""
    try:
        from core.profile_context import ProfileScope
        from llm_resolver import get_effective_llm_config

        with ProfileScope(pid):
            cfg = await get_effective_llm_config("tool_assistant", project_id)
        if cfg is None:
            return None
        model = str(cfg.get_model() or "")
        api_base = str(cfg.get_api_base() or "")
        provider_kind = str(getattr(cfg, "provider_kind", None) or getattr(cfg, "source", None) or "")
        provider_id = str(getattr(cfg, "provider_id", None) or "")
        if not (model or api_base or provider_kind or provider_id):
            return None
        return f"{provider_kind}|{provider_id}|{api_base}|{model}"
    except Exception:
        return None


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
            cur_model_id = await _current_model_identity(pid, project_id) if isinstance(chat_id, int) else None
            bound_model_id = _session_model_id.get((pid, scope_key, chat_id)) if isinstance(chat_id, int) else None
            model_changed = bool(
                isinstance(chat_id, int)
                and cur_model_id is not None
                and bound_model_id is not None
                and bound_model_id != cur_model_id
            )
            unverified = isinstance(chat_id, int) and (pid, scope_key, chat_id) not in _verified_chats
            # Rotate if this process has not yet verified `chat_id` (orphaned pre-restart chat with
            # prior turns, even if a read-only create=False lookup already observed it) OR if the
            # resolved Fast model/provider changed since `chat_id` started.
            # Never port conversation history across a model/provider switch.
            if isinstance(chat_id, int) and (unverified or model_changed):
                needs_open = False
                rotation_failed = False
                recovery_lock = _recovery_locks.setdefault(key, asyncio.Lock())
                async with recovery_lock:
                    live_now = await scoped.chat_for(pid, KIND, scope_key)
                    if live_now is None or _is_fenced(key, live_now):
                        # A sibling call already retired or fenced this scope's chat while we waited.
                        needs_open = True
                    else:
                        if isinstance(live_now, int) and live_now != chat_id:
                            # A sibling call already rotated `chat_id` while we waited for the lock.
                            chat_id = live_now
                            bound_model_id = _session_model_id.get((pid, scope_key, chat_id))
                            model_changed = bool(
                                cur_model_id is not None
                                and bound_model_id is not None
                                and bound_model_id != cur_model_id
                            )
                        unverified_now = (pid, scope_key, chat_id) not in _verified_chats
                        should_rotate = model_changed or (
                            unverified_now and await _chat_has_prior_turns(pid, chat_id)
                        )
                        if should_rotate:
                            reason = (
                                f"model switched ({bound_model_id} -> {cur_model_id})"
                                if model_changed
                                else "orphaned pre-restart chat"
                            )
                            log.info(
                                "[fluent_session] rotating chat %s for scope=%s (%s)",
                                chat_id, scope_key, reason,
                            )
                            try:
                                token = (pid, chat_id)
                                scoped._recovering_chats.add(token)
                                try:
                                    await scoped.end(pid, chat_id)
                                finally:
                                    scoped._recovering_chats.discard(token)
                                clear_scope_state(scope_key, profile_id=pid, retired_chat_id=chat_id)
                                needs_open = True
                            except Exception as exc:
                                log.warning("[fluent_session] failed to rotate chat %s: %s", chat_id, exc)
                                # Fence the old chat and keep its model binding intact so we never
                                # return old-model history or silently rebind it to the new model.
                                _fence_chat_id(key, chat_id)
                                rotation_failed = True
                        else:
                            _observe_chat_id(pid, scope_key, chat_id)
                            _verified_chats.add((pid, scope_key, chat_id))
                            if cur_model_id is not None:
                                _session_model_id[(pid, scope_key, chat_id)] = cur_model_id
                if rotation_failed:
                    return f"none:{_session_epochs.get(key, 0)}"
                if needs_open:
                    # Check teardown generation BEFORE opening a replacement so an explicit
                    # reset that finished while we rotated never leaks a fresh live chat.
                    if (
                        _ending_count.get(key, 0) > 0
                        or _teardown_epochs.get(key, 0) != pre_teardown
                        or scoped._scope_end_revs.get(rev_key, 0) != pre_end_rev
                    ):
                        return f"none:{_session_epochs.get(key, 0)}"
                    # Open the replacement OUTSIDE recovery_lock so _open_unfenced_chat never
                    # deadlocks re-acquiring recovery_lock when fenced chat IDs are present.
                    try:
                        replacement = await _open_unfenced_chat(pid, scope_key, project_id)
                    except scoped.ScopeEnded:
                        return f"none:{_session_epochs.get(key, 0)}"
                    except Exception as exc:
                        log.warning("[fluent_session] failed to open replacement chat after rotation: %s", exc)
                        return f"none:{_session_epochs.get(key, 0)}"
                    if (
                        replacement is None
                        or _is_fenced(key, replacement)
                        or _ending_count.get(key, 0) > 0
                        or _teardown_epochs.get(key, 0) != pre_teardown
                        or scoped._scope_end_revs.get(rev_key, 0) != pre_end_rev
                    ):
                        return f"none:{_session_epochs.get(key, 0)}"
                    chat_id = replacement
                    _observe_chat_id(pid, scope_key, chat_id)
                    if isinstance(chat_id, int):
                        _verified_chats.add((pid, scope_key, chat_id))
                        if cur_model_id is not None:
                            _session_model_id[(pid, scope_key, chat_id)] = cur_model_id
            else:
                _observe_chat_id(pid, scope_key, chat_id)
                if isinstance(chat_id, int) and cur_model_id is not None:
                    _session_model_id.setdefault((pid, scope_key, chat_id), cur_model_id)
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


def parse_state(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Any:
    """Return the per-session unified ``ParseState`` for ``(scope_key, session_id)``."""
    from prompt_programs.unified_parse import ParseState

    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key) or scope_key
    sid = session_id or ""
    if session_id and not _is_session_current_sync(pid, cleaned, session_id):
        return ParseState()
    key = (pid, cleaned, sid)
    state = _parse_states.get(key)
    if state is None:
        state = ParseState()
        _parse_states[key] = state
    return state


def _schedule_fork_cleanup(metas: Sequence[Optional[dict]]) -> None:
    """Schedule best-effort background cleanup of retired persistent slot forks."""
    valid = [m for m in metas if isinstance(m, dict) and m.get("vendor_session_id")]
    if not valid:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _clean() -> None:
        for meta in valid:
            await scoped.cleanup_persistent_fork(meta)

    loop.create_task(_clean())


def slot_fork_state(
    scope_key: str,
    pool_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return the persistent per-slot fork record for ``pool_key``, if one exists."""
    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key) or scope_key
    sid = session_id or ""
    if session_id and not _is_session_current_sync(pid, cleaned, session_id):
        return None
    bucket = _slot_forks.get((pid, cleaned, sid))
    return bucket.get(pool_key) if bucket else None


def _get_parent_tracker(
    pid: str,
    scope_key: str,
    chat_id: int,
    *,
    create: bool = True,
) -> Optional[context_budget.ContextTracker]:
    """Return (and optionally create) the bounded in-memory ``ContextTracker`` for a parent chat."""
    cleaned = normalize_scope_key(scope_key) or scope_key
    tkey = (pid, cleaned, chat_id)
    tracker = _parent_trackers.get(tkey)
    if tracker is not None:
        if create:
            _parent_trackers.move_to_end(tkey)
        return tracker
    if not create:
        return None
    sys_tok = context_budget.estimate_tokens(system_prompt(pid))
    win, win_src = context_budget.resolve_context_window_sync(profile_id=pid)
    tracker = context_budget.ContextTracker(
        system_tokens=sys_tok,
        estimated_tokens=sys_tok,
        context_window=win,
        window_source=win_src,
    )
    _parent_trackers[tkey] = tracker
    while len(_parent_trackers) > _MAX_TRACKER_SESSIONS:
        _parent_trackers.popitem(last=False)
    return tracker


def parent_context_tracker(
    scope_key: str,
    chat_id: int,
    *,
    profile_id: Optional[str] = None,
    create: bool = True,
) -> Optional[context_budget.ContextTracker]:
    """Return the ``ContextTracker`` for ``(scope_key, chat_id)``."""
    return _get_parent_tracker(_profile(profile_id), scope_key, chat_id, create=create)


def rollover_target(
    scope_key: str,
    session_id: Optional[str],
    *,
    profile_id: Optional[str] = None,
) -> Optional[str]:
    """Follow budget-rollover forwarding from ``session_id`` to the current live replacement, if any.

    Returns ``None`` when ``session_id`` was ended by user teardown or is not forwarded to a
    currently live session.
    """
    if not session_id:
        return None
    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key) or scope_key
    cur = session_id
    for _ in range(16):
        nxt = _rollover_forward.get((pid, cleaned, cur))
        if not nxt or nxt == cur:
            break
        cur = nxt
    if cur == session_id:
        return None
    if not _is_session_current_sync(pid, cleaned, cur):
        return None
    return cur


def _clear_chat_caches_only(pid: str, scope_key: str, old_chat_id: int) -> None:
    """Drop in-memory caches and persistent forks belonging solely to ``old_chat_id``.

    Unlike ``clear_scope_state``, this does not cancel active scope tasks or erase
    ``_parent_trackers``, allowing budget rollover to continue seamlessly onto the
    replacement parent while keeping retired session metrics visible in Inspector.
    """
    cleaned = normalize_scope_key(scope_key) or scope_key
    old_sid = f"chat:{old_chat_id}"
    ckey = (pid, cleaned, old_sid)
    for store in (_input_roles, _reader_cache, _ages_cache, _parse_states):
        store.pop(ckey, None)
    cleanup_metas: List[dict] = []
    bucket = _slot_forks.pop(ckey, None) or {}
    for rec in bucket.values():
        meta = rec.get("cleanup_meta")
        if isinstance(meta, dict):
            cleanup_metas.append(meta)
    if cleanup_metas:
        _schedule_fork_cleanup(cleanup_metas)
    for pk in [k for k in _pending_fork_rollover if k[:3] == ckey]:
        _pending_fork_rollover.pop(pk, None)
    _session_model_id.pop((pid, cleaned, old_chat_id), None)
    _verified_chats.discard((pid, cleaned, old_chat_id))


async def _rollover_parent_locked(
    pid: str,
    scope_key: str,
    old_chat_id: int,
    *,
    project_id: Optional[int],
    incoming_tokens: int,
    reason: Optional[str] = None,
) -> Optional[int]:
    """Instantaneously retire ``old_chat_id`` and open a fresh parent chat for ``scope_key``.

    Must be called while holding ``_scope_lock(pid, scope_key)``. Retires ``old_chat_id``
    via ``scoped.end`` without bumping ``_teardown_epochs`` or ``_scope_end_revs``, keeping
    the ended parent visible in Inspector with its ``rollover_reason`` and token stats.
    """
    cleaned = normalize_scope_key(scope_key) or scope_key
    key = (pid, cleaned)
    if _ending_count.get(key, 0) > 0 or _is_fenced(key, old_chat_id):
        return None
    old_tracker = _get_parent_tracker(pid, cleaned, old_chat_id, create=True)
    assert old_tracker is not None
    win, win_src = await context_budget.resolve_context_window(project_id=project_id, profile_id=pid)
    old_tracker.set_window(win, win_src)
    eff_reason = reason or context_budget.format_rollover_reason(
        "parent",
        current_tokens=old_tracker.current_tokens,
        incoming_tokens=incoming_tokens,
        budget=old_tracker.soft_budget,
        window=old_tracker.context_window,
    )

    prev_model_id = _session_model_id.get((pid, cleaned, old_chat_id))
    _fence_chat_id(key, old_chat_id)
    token = (pid, old_chat_id)
    scoped._recovering_chats.add(token)
    try:
        await scoped.end(pid, old_chat_id)
    except scoped.StillRunning:
        log.warning(
            "fluent parent chat still running during budget rollover",
            scope_key=cleaned,
            chat_id=old_chat_id,
        )
        return None
    finally:
        scoped._recovering_chats.discard(token)

    _clear_chat_caches_only(pid, cleaned, old_chat_id)

    try:
        new_chat_id = await scoped.open_chat(pid, KIND, cleaned, project_id=project_id)
    except scoped.ScopeEnded:
        return None
    if new_chat_id is None or new_chat_id == old_chat_id or _is_fenced(key, new_chat_id):
        return None

    old_sid = f"chat:{old_chat_id}"
    new_sid = f"chat:{new_chat_id}"
    _last_chat_id[key] = new_chat_id
    _verified_chats.add((pid, cleaned, new_chat_id))
    if prev_model_id is not None:
        _session_model_id[(pid, cleaned, new_chat_id)] = prev_model_id
    _session_epochs[key] = _session_epochs.get(key, 0) + 1
    _state_version[key] = _state_version.get(key, 0) + 1
    _rollover_forward[(pid, cleaned, old_sid)] = new_sid

    old_tracker.rollover_reason = eff_reason
    old_tracker.rolled_over_to_chat_id = new_chat_id

    new_tracker = _get_parent_tracker(pid, cleaned, new_chat_id, create=True)
    assert new_tracker is not None
    new_tracker.set_window(old_tracker.context_window, old_tracker.window_source)
    new_tracker.rolled_over_from_chat_id = old_chat_id

    log.info(
        "fluent parent session rolled over cleanly due to context budget",
        scope_key=cleaned,
        old_chat_id=old_chat_id,
        new_chat_id=new_chat_id,
        reason=eff_reason,
    )
    return new_chat_id


async def rollover_parent_if_needed(
    scope_key: str,
    incoming_text: str,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    session_id: Optional[str] = None,
    image_count: int = 0,
) -> Tuple[Optional[str], bool]:
    """Roll over the live parent session instantaneously if ``incoming_text`` would cross budget.

    Returns ``(session_id, rolled_over)``. When ``rolled_over`` is ``True``, callers like
    ``unified_parse.ensure_parsed`` immediately switch to the fresh parent session and run
    a full initial parse instead of a delta prompt.
    """
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return session_id, False
    pid = _profile(profile_id)
    key = (pid, cleaned)
    if _ending_count.get(key, 0) > 0:
        return session_id, False

    lock = _scope_lock(pid, cleaned)
    async with lock:
        if _ending_count.get(key, 0) > 0:
            return session_id, False
        chat_id = _parse_chat_id_from_session(session_id)
        if chat_id is None:
            try:
                chat_id = await scoped.chat_for(pid, KIND, cleaned)
            except Exception:
                chat_id = None
        if chat_id is None or _is_fenced(key, chat_id):
            return session_id, False
        if session_id and not _is_session_current_sync(pid, cleaned, session_id):
            return session_id, False

        tracker = _get_parent_tracker(pid, cleaned, chat_id, create=True)
        assert tracker is not None
        win, win_src = await context_budget.resolve_context_window(project_id=project_id, profile_id=pid)
        tracker.set_window(win, win_src)

        incoming_tokens = context_budget.estimate_turn_input_tokens(
            incoming_text, image_count=image_count,
        )
        if not tracker.should_rollover(incoming_tokens):
            return f"chat:{chat_id}", False

        new_chat_id = await _rollover_parent_locked(
            pid,
            cleaned,
            chat_id,
            project_id=project_id,
            incoming_tokens=incoming_tokens,
        )
        if new_chat_id is None:
            return f"chat:{chat_id}", False
        return f"chat:{new_chat_id}", True


def _ensure_fork_tracker(
    pid: str,
    scope_key: str,
    chat_id: int,
    fork_rec: Dict[str, Any],
) -> context_budget.ContextTracker:
    """Return (or initialize) the ``ContextTracker`` for a persistent slot fork.

    Seeded with the parent session's cumulative prefix tokens and context window so
    fork rollover accurately accounts for inherited parent history + fork turns.
    """
    tracker = fork_rec.get("context_tracker")
    if isinstance(tracker, context_budget.ContextTracker):
        return tracker
    parent_tracker = _get_parent_tracker(pid, scope_key, chat_id, create=True)
    assert parent_tracker is not None
    base_tokens = parent_tracker.current_tokens
    tracker = context_budget.ContextTracker(
        system_tokens=base_tokens,
        estimated_tokens=base_tokens,
        tokens_source=parent_tracker.tokens_source,
        context_window=parent_tracker.context_window,
        window_source=parent_tracker.window_source,
    )
    fork_rec["context_tracker"] = tracker
    return tracker


async def rollover_slot_fork_if_needed(
    scope_key: str,
    pool_key: str,
    incoming_text: str,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    session_id: Optional[str] = None,
) -> bool:
    """Drop a persistent slot fork if its next turn would cross the soft context budget.

    Returns ``True`` when the old fork handle was retired so the caller can immediately
    re-fork off the current parent using ``fork_first_turn(..., have=...)`` to preserve
    already-written variants without repeating them.
    """
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return False
    pid = _profile(profile_id)
    sid = session_id or ""
    if sid and not _is_session_current_sync(pid, cleaned, sid):
        return False
    bucket = _slot_forks.get((pid, cleaned, sid))
    fork_rec = bucket.get(pool_key) if bucket else None
    if fork_rec is None or int(fork_rec.get("turn_count") or 0) <= 0:
        return False

    chat_id = _parse_chat_id_from_session(sid)
    if chat_id is None:
        last = _last_chat_id.get((pid, cleaned))
        chat_id = last if isinstance(last, int) else None

    slot_lock: asyncio.Lock = fork_rec["lock"]
    async with slot_lock:
        cur_bucket = _slot_forks.get((pid, cleaned, sid))
        if not cur_bucket or cur_bucket.get(pool_key) is not fork_rec:
            return False
        if int(fork_rec.get("turn_count") or 0) <= 0:
            return False

        fork_tracker = (
            _ensure_fork_tracker(pid, cleaned, chat_id, fork_rec)
            if chat_id is not None
            else fork_rec.get("context_tracker")
        )
        if not isinstance(fork_tracker, context_budget.ContextTracker):
            return False

        win, win_src = await context_budget.resolve_context_window(project_id=project_id, profile_id=pid)
        fork_tracker.set_window(win, win_src)

        incoming_tokens = context_budget.estimate_turn_input_tokens(incoming_text)
        if not fork_tracker.should_rollover(incoming_tokens):
            return False

        reason = context_budget.format_rollover_reason(
            "fork",
            current_tokens=fork_tracker.current_tokens,
            incoming_tokens=incoming_tokens,
            budget=fork_tracker.soft_budget,
            window=fork_tracker.context_window,
        )
        old_fork_id = fork_rec.get("fork_id")
        cur_bucket.pop(pool_key, None)
        meta = fork_rec.get("cleanup_meta")
        if isinstance(meta, dict):
            _schedule_fork_cleanup([meta])
            fork_rec["cleanup_meta"] = None
        _pending_fork_rollover[(pid, cleaned, sid, pool_key)] = {
            "from_fork_id": old_fork_id,
            "reason": reason,
        }
        if chat_id is not None:
            parent_tracker = _get_parent_tracker(pid, cleaned, chat_id, create=True)
            if parent_tracker is not None:
                parent_tracker.fork_rollover_count += 1
        log.info(
            "fluent slot fork rolled over cleanly due to context budget",
            scope_key=cleaned,
            pool_key=pool_key,
            old_fork_id=old_fork_id,
            reason=reason,
        )
        return True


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


def cancel_suggest_scope(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    retired_chat_id: Any = None,
) -> bool:
    """Cancel any in-flight scoped ``/suggest`` task for this tab scope.

    When ``retired_chat_id`` is given (chat rollover discovery), only cancels a
    suggest task bound to that retired chat generation and never cancels the task
    that discovered the replacement chat.
    """
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return False
    key = (_profile(profile_id), cleaned)
    prev = _suggest_tasks.get(key)
    if prev is None:
        return False
    if retired_chat_id is not None:
        if prev is _current_suggest_task.get():
            return False
        if _suggest_task_chat.get(prev) != retired_chat_id:
            return False
    _suggest_tasks.pop(key, None)
    _suggest_task_chat.pop(prev, None)
    if not prev.done():
        _canceled_suggest_tasks.add(prev)
        prev.cancel()
        return True
    return False


async def run_scoped_suggest(
    scope_key: str,
    fn: Callable[[], Any],
    *,
    profile_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Run one latest-wins scoped ``/suggest`` task owned by the Fluent session lifecycle.

    Cancels any prior in-flight suggest task for the same ``(profile_id, scope_key)``,
    and is itself canceled when ``clear_scope_state`` / ``end_session`` runs.
    Returns ``(result, canceled)`` where ``canceled=True`` indicates superseding or teardown.
    """
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        return await fn(), False
    key = (_profile(profile_id), cleaned)
    prev = _suggest_tasks.get(key)
    if prev is not None and not prev.done():
        _canceled_suggest_tasks.add(prev)
        prev.cancel()

    async def _run() -> Any:
        token = _current_suggest_task.set(asyncio.current_task())
        try:
            return await fn()
        finally:
            _current_suggest_task.reset(token)

    task = asyncio.create_task(_run())
    _suggest_tasks[key] = task
    try:
        return await task, False
    except asyncio.CancelledError:
        cur = asyncio.current_task()
        outer_canceled = cur is not None and cur.cancelling() > 0
        if not outer_canceled and (task in _canceled_suggest_tasks or task.cancelled()):
            return None, True
        if not task.done():
            task.cancel()
        raise
    finally:
        if _suggest_tasks.get(key) is task:
            _suggest_tasks.pop(key, None)
        _suggest_task_chat.pop(task, None)
        _canceled_suggest_tasks.discard(task)


def clear_scope_state(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    retired_chat_id: Any = None,
    new_chat_id: Any = None,
) -> None:
    pid = _profile(profile_id)
    key = (pid, scope_key)
    new_sid = f"chat:{new_chat_id}" if new_chat_id is not None else None
    for store in (_input_roles, _reader_cache, _ages_cache):
        for k in [entry for entry in store if entry[:2] == key and (new_sid is None or entry[2] != new_sid)]:
            store.pop(k, None)
    for k in [entry for entry in _parse_states if entry[:2] == key and (new_sid is None or entry[2] != new_sid)]:
        st = _parse_states.pop(k, None)
        if st is not None:
            for t in list(getattr(st, "inflight", {}).values()):
                if not t.done():
                    t.cancel()
    cleanup_metas: List[dict] = []
    for k in [entry for entry in _slot_forks if entry[:2] == key and (new_sid is None or entry[2] != new_sid)]:
        bucket = _slot_forks.pop(k, None) or {}
        for rec in bucket.values():
            meta = rec.get("cleanup_meta")
            if isinstance(meta, dict):
                cleanup_metas.append(meta)
    if cleanup_metas:
        _schedule_fork_cleanup(cleanup_metas)
    for k in [entry for entry in _rollover_forward if entry[:2] == key]:
        _rollover_forward.pop(k, None)
    for k in [entry for entry in _pending_fork_rollover if entry[:2] == key and (new_sid is None or entry[2] != new_sid)]:
        _pending_fork_rollover.pop(k, None)
    for k in [entry for entry in _session_model_id if entry[:2] == key and (new_chat_id is None or entry[2] != new_chat_id)]:
        _session_model_id.pop(k, None)
    for k in [entry for entry in _verified_chats if entry[:2] == key and (new_chat_id is None or entry[2] != new_chat_id)]:
        _verified_chats.discard(k)
    _last_chat_id.pop(key, None)
    _parent_locks.pop(key, None)
    _session_epochs[key] = _session_epochs.get(key, 0) + 1
    _state_version[key] = _state_version.get(key, 0) + 1
    cancel_suggest_scope(scope_key, profile_id=pid, retired_chat_id=retired_chat_id)
    try:
        from prompt_programs import slots
        retired_sid = f"chat:{retired_chat_id}" if retired_chat_id is not None else None
        slots.cancel_scope(scope_key, profile_id=pid, retired_session_id=retired_sid)
    except Exception:  # noqa: BLE001 - best effort cancellation
        pass


_STD_B64_SET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_DATA_IMAGE_URI_PREFIX_RE = re.compile(
    r"data:image\\{0,8}/[a-zA-Z0-9.+-]+(?:;[a-zA-Z0-9=._-]+)*;base64,",
    re.IGNORECASE,
)
_DATA_FIELD_PREFIX_RE = re.compile(r"""(\\{0,8}["'])data\1\s*:\s*(\\{0,8}["'])""")
_IMAGE_MARKER_BEFORE_RE = re.compile(
    r"""(\\{0,8}["'])(?:type|media_type|mimeType|mime_type|inlineData|inline_data)\1\s*:\s*(?:(\\{0,8}["'])(?:base64|image(?:\\{0,8}/[a-zA-Z0-9.+-]+)?)\2|\{)""",
    re.IGNORECASE,
)
_IMAGE_MARKER_AFTER_RE = re.compile(
    r"""(\\{0,8}["'])(?:type|media_type|mimeType|mime_type)\1\s*:\s*(\\{0,8}["'])(?:base64|image(?:\\{0,8}/[a-zA-Z0-9.+-]*)?)""",
    re.IGNORECASE,
)
_IMAGE_B64_MAGIC_RE = re.compile(
    r"^(?:iVBORw0KGgo|/9j/|R0lGOD|UklGR|PHN2Zy|PD94bWwg|Qk0|SUkq|TU0A)"
)


def _consume_b64_token(text: str, pos: int) -> Tuple[int, Optional[str], str]:
    """Consume one base64 or wrapped-whitespace token in O(1) without regex backtracking."""
    n = len(text)
    ch = text[pos]
    if ch in _STD_B64_SET:
        return pos + 1, "std", ch
    if ch == "_" or ch == "-":
        return pos + 1, "url", ch
    if ch == "\r" or ch == "\n":
        return pos + 1, "nl", ""
    if ch == " " or ch == "\t":
        return pos + 1, "hws", ""
    if ch == "%" and pos + 3 <= n and text[pos + 1] in _HEX_DIGITS and text[pos + 2] in _HEX_DIGITS:
        hex2 = text[pos + 1 : pos + 3].lower()
        if hex2 in ("0a", "0d"):
            return pos + 3, "nl", ""
        if hex2 in ("09", "20"):
            return pos + 3, "hws", ""
        norm = {"2b": "+", "2f": "/", "3d": "="}.get(hex2, "")
        return pos + 3, "std", norm
    if ch == "\\":
        bs_end = pos + 1
        while bs_end < n and text[bs_end] == "\\":
            bs_end += 1
        if bs_end < n:
            esc = text[bs_end]
            if esc == "/":
                return bs_end + 1, "std", "/"
            if esc == "r" or esc == "n":
                return bs_end + 1, "nl", ""
            if esc == "t":
                return bs_end + 1, "hws", ""
            if (esc == "u" or esc == "U") and bs_end + 5 <= n:
                hex4 = text[bs_end + 1 : bs_end + 5].lower()
                if hex4 in ("000a", "000d"):
                    return bs_end + 5, "nl", ""
                if hex4 in ("0009", "0020"):
                    return bs_end + 5, "hws", ""
                if hex4 == "002b":
                    return bs_end + 5, "std", "+"
                if hex4 == "002f":
                    return bs_end + 5, "std", "/"
                if hex4 == "003d":
                    return bs_end + 5, "std", "="
    return pos, None, ""


def _only_whitespace_to_end(text: str, pos: int) -> bool:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos == n


def _redact_data_image_uris(text: str) -> str:
    n = len(text)
    out: List[str] = []
    out_pos = 0
    search_pos = 0
    while search_pos < n:
        match = _DATA_IMAGE_URI_PREFIX_RE.search(text, search_pos)
        if match is None:
            break
        val_start = match.end()
        if text.startswith("[redacted-base64]", val_start):
            search_pos = val_start + len("[redacted-base64]")
            continue
        i = val_start
        last_b64_end = val_start
        saw_b64 = False
        saw_padding = False
        while i < n:
            ws_start = i
            ws_has_nl = False
            while i < n:
                nxt, kind, _ = _consume_b64_token(text, i)
                if kind == "nl":
                    ws_has_nl = True
                    i = nxt
                elif kind == "hws":
                    i = nxt
                else:
                    break
            if i > ws_start and saw_b64 and (not ws_has_nl or saw_padding):
                break
            if i >= n:
                break
            if _DATA_IMAGE_URI_PREFIX_RE.match(text, i) is not None:
                break
            nxt, kind, norm = _consume_b64_token(text, i)
            if kind not in ("std", "url"):
                break
            if saw_padding and norm != "=":
                break
            saw_b64 = True
            while kind in ("std", "url"):
                if saw_padding and norm != "=":
                    break
                if norm == "=":
                    saw_padding = True
                i = nxt
                last_b64_end = i
                if i >= n:
                    break
                nxt, kind, norm = _consume_b64_token(text, i)
        if saw_b64:
            out.append(text[out_pos:val_start])
            out.append("[redacted-base64]")
            out_pos = last_b64_end
            search_pos = last_b64_end
        else:
            search_pos = val_start
    if not out:
        return text
    out.append(text[out_pos:])
    return "".join(out)


def _has_nearby_image_marker(text: str, field_start: int, value_end: int, delim_len: int, closed: bool) -> bool:
    before = text[max(0, field_start - 256) : field_start]
    last_close = before.rfind("}")
    if last_close != -1:
        before = before[last_close + 1 :]
    if _IMAGE_MARKER_BEFORE_RE.search(before):
        return True
    if closed:
        after_start = value_end + delim_len
        after = text[after_start : after_start + 256]
        for sep in ("}", "{"):
            sep_idx = after.find(sep)
            if sep_idx != -1:
                after = after[:sep_idx]
        if _IMAGE_MARKER_AFTER_RE.search(after):
            return True
    return False


def _redact_json_image_data_fields(text: str) -> str:
    n = len(text)
    out: List[str] = []
    out_pos = 0
    search_pos = 0
    while search_pos < n:
        match = _DATA_FIELD_PREFIX_RE.search(text, search_pos)
        if match is None:
            break
        val_start = match.end()
        if text.startswith("[redacted-base64]", val_start):
            search_pos = val_start + len("[redacted-base64]")
            continue
        delim = match.group(2)
        i = val_start
        b64_count = 0
        std_b64_count = 0
        prefix_chars: List[str] = []
        closed = False
        at_eof_trunc = False
        clean_stop = False
        has_inline_space = False
        pending_hws = False
        pending_nl = False
        last_b64_end = val_start

        while i < n:
            if text.startswith(delim, i):
                closed = True
                clean_stop = True
                break
            nxt, kind, norm = _consume_b64_token(text, i)
            if kind in ("std", "url"):
                if b64_count > 0 and pending_hws and not pending_nl:
                    has_inline_space = True
                pending_hws = False
                pending_nl = False
                b64_count += 1
                if kind == "std":
                    std_b64_count += 1
                if len(prefix_chars) < 16 and norm:
                    prefix_chars.append(norm)
                i = nxt
                last_b64_end = i
            elif kind == "nl":
                pending_nl = True
                i = nxt
            elif kind == "hws":
                pending_hws = True
                i = nxt
            else:
                if text.startswith("...", i):
                    j = i + 3
                    while j < n and text[j] == ".":
                        j += 1
                    if _only_whitespace_to_end(text, j):
                        at_eof_trunc = True
                        clean_stop = True
                elif text.startswith("…", i) and _only_whitespace_to_end(text, i + 1):
                    at_eof_trunc = True
                    clean_stop = True
                break
        else:
            at_eof_trunc = True
            clean_stop = True

        should_redact = False
        if b64_count > 0:
            has_marker = _has_nearby_image_marker(text, match.start(), i, len(delim), closed)
            if has_marker:
                should_redact = True
            elif not has_inline_space and (clean_stop or text.startswith("...", i) or text.startswith("…", i)):
                if (
                    _IMAGE_B64_MAGIC_RE.match("".join(prefix_chars))
                    or std_b64_count >= 24
                    or b64_count >= 48
                    or (at_eof_trunc and b64_count >= 8)
                ):
                    should_redact = True

        if should_redact:
            replace_end = i if closed else last_b64_end
            out.append(text[out_pos:val_start])
            out.append("[redacted-base64]")
            out_pos = replace_end
            search_pos = replace_end + (len(delim) if closed else 0)
        else:
            search_pos = val_start

    if not out:
        return text
    out.append(text[out_pos:])
    return "".join(out)


def _clip_trace_text(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    cleaned = _redact_data_image_uris(text)
    cleaned = _redact_json_image_data_fields(cleaned)
    if len(cleaned) <= _MAX_TRACE_TEXT_CHARS:
        return cleaned
    return cleaned[:_MAX_TRACE_TEXT_CHARS] + "\n… [truncated]"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_chat_id_from_session(session_id: Optional[str]) -> Optional[int]:
    if not session_id or not session_id.startswith("chat:"):
        return None
    try:
        return int(session_id.split(":", 1)[1])
    except (TypeError, ValueError):
        return None


def _infer_call_meta(
    kind: str,
    system_text: Optional[str],
    user_text: Optional[str],
) -> Tuple[str, str]:
    blob = f"{system_text or ''}\n{user_text or ''}".lower()
    if kind == "parent":
        if "updated my fluent template" in blob or "only what's new or changed" in blob:
            return ("parse_prompt_delta", "Update parsed prompt (delta)")
        if "parsedprompt" in blob or "analyze my fluent prompt template" in blob:
            return ("parse_prompt", "Parse prompt")
        if "want to add variety to it" in blob or "wider kind" in blob:
            return ("suggest_kind", "Suggest kind")
        if "same_intent" in blob or "preserved" in blob or "prompt edit" in blob or "edit check" in blob:
            return ("edit_check", "Edit check")
        if "subject_ages" in blob or "minors" in blob or "depicts people" in blob or "age" in blob and "under 18" in blob:
            return ("ages_check", "Ages check")
        if "input_roles" in blob or ("change" in blob and "reference" in blob and "image" in blob):
            return ("input_roles", "Input image roles")
        if "attached element" in blob or ("element" in blob and "resolve" in blob):
            return ("element_resolve", "Resolve elements")
        if "suggest" in blob and ("slot" in blob or "variable" in blob or "bracket" in blob):
            return ("suggest_slots", "Suggest slots")
        if "enumerated" in blob or "list_read" in blob or "alternatives" in blob and "slot" in blob:
            return ("list_read", "Read list slot")
        if "<slot" in blob or "slot" in blob:
            return ("slot_read", "Read prompt & slots")
        return ("parent_turn", "Parent turn")
    # fork
    if "same_intent" in blob or "preserved" in blob or "prompt edit" in blob or "edit check" in blob:
        return ("edit_check", "Edit check")
    if "ideogram" in blob or "text_on_image" in blob or "quoted_text" in blob:
        return ("finalize_ideogram_json", "Finalize Ideogram JSON")
    if "translate" in blob and ("improve" in blob or "expand" in blob or "rewrite" in blob):
        return ("finalize_improve_translate", "Improve & translate")
    if "translate" in blob:
        return ("finalize_translate", "Translate prompt")
    if "jsonl" in blob or "variant" in blob or "replacement" in blob:
        return ("variant_write", "Write slot variants")
    if "wider kind" in blob:
        return ("suggest_kind", "Suggest kind")
    if "suggest" in blob and ("slot" in blob or "variable" in blob or "bracket" in blob):
        return ("suggest_slots", "Suggest slots")
    if "enumerated" in blob or "list_read" in blob or ("alternatives" in blob and "slot" in blob):
        return ("list_read", "Read list slot")
    if "<slot" in blob or "slot" in blob:
        return ("slot_read", "Read prompt & slots")
    if "improve" in blob or "rewrite" in blob or "enhance" in blob:
        return ("finalize_improve", "Improve prompt")
    return ("fork_turn", "Fork turn")


def _resolve_call_meta(
    kind: str,
    system_text: Optional[str],
    user_text: Optional[str],
) -> Tuple[str, str]:
    tagged = _current_trace_meta.get()
    if tagged is not None:
        op, label = tagged
        if op:
            return (op, label or op.replace("_", " ").title())
    return _infer_call_meta(kind, system_text, user_text)


def _append_trace_entry(pid: str, scope_key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = normalize_scope_key(scope_key) or scope_key
    key = (pid, cleaned)
    bucket = _trace_store.get(key)
    if bucket is None:
        bucket = []
        _trace_store[key] = bucket
    else:
        _trace_store.move_to_end(key)
    bucket.append(entry)
    if len(bucket) > _MAX_TRACE_CALLS_PER_SCOPE:
        del bucket[:-_MAX_TRACE_CALLS_PER_SCOPE]
    while len(_trace_store) > _MAX_TRACE_SCOPES:
        _trace_store.popitem(last=False)
    return entry


def _mem_parent_turn_high_water(pid: str, scope_key: str, chat_id: int) -> int:
    cleaned = normalize_scope_key(scope_key) or scope_key
    bucket = _trace_store.get((pid, cleaned))
    if not bucket:
        return 0
    high = 0
    for entry in bucket:
        if entry.get("chat_id") == chat_id and entry.get("kind") == "parent":
            idx = entry.get("turn_index")
            if isinstance(idx, int) and idx > high:
                high = idx
    return high


def _make_trace_entry(
    *,
    kind: str,
    chat_id: Optional[int],
    op: str,
    label: str,
    request_system: Optional[str],
    request_text: str,
    image_count: int,
    turn_index: Optional[int] = None,
    parent_turn_index: Optional[int] = None,
    fork_id: Optional[str] = None,
    fork_turn_index: Optional[int] = None,
    system_prompt_override: Optional[str] = None,
    status: str = "running",
    error: Optional[str] = None,
    error_code: Optional[str] = None,
    rollover_reason: Optional[str] = None,
    rolled_over_from_fork_id: Optional[str] = None,
) -> Dict[str, Any]:
    seq = next(_trace_seq)
    now = _now_iso()
    return {
        "call_id": f"call-{seq}-{uuid.uuid4().hex[:8]}",
        "seq": seq,
        "chat_id": chat_id,
        "kind": kind,
        "op": op,
        "label": label,
        "status": status,
        "turn_index": turn_index,
        "parent_turn_index": parent_turn_index,
        "parent_anchor_item_id": None,
        "user_item_id": None,
        "fork_id": fork_id,
        "fork_turn_index": fork_turn_index,
        "forked": False,
        "fork_mode": None,
        "fork_reason": None,
        "driver": None,
        "model": None,
        "vendor_session_id": None,
        "context_tokens": None,
        "context_budget": None,
        "context_window": None,
        "context_tokens_source": None,
        "rollover_reason": rollover_reason,
        "rolled_over_from_fork_id": rolled_over_from_fork_id,
        "request_system": _clip_trace_text(request_system),
        "request_text": _clip_trace_text(request_text),
        "system_prompt_override": _clip_trace_text(system_prompt_override),
        "image_count": image_count,
        "response_text": None,
        "error": _clip_trace_text(error),
        "error_code": error_code,
        "started_at": now,
        "ended_at": now if status != "running" else None,
        "duration_ms": 0 if status != "running" else None,
        "source": "memory",
    }


def _finish_trace_entry(
    entry: Dict[str, Any],
    started_mono: float,
    *,
    status: str,
    response_text: Optional[str] = None,
    error: Optional[str] = None,
    error_code: Optional[str] = None,
    result: Any = None,
) -> None:
    entry["status"] = status
    entry["ended_at"] = _now_iso()
    entry["duration_ms"] = max(0, int((time.monotonic() - started_mono) * 1000))
    if response_text is not None:
        entry["response_text"] = _clip_trace_text(response_text)
    if error is not None:
        entry["error"] = _clip_trace_text(error)
    if error_code is not None:
        entry["error_code"] = error_code
    if result is not None:
        if getattr(result, "driver", None):
            entry["driver"] = result.driver
        if getattr(result, "model", None):
            entry["model"] = result.model
        if getattr(result, "vendor_session_id", None):
            entry["vendor_session_id"] = result.vendor_session_id
        uid = getattr(result, "user_item_id", None)
        if isinstance(uid, int):
            entry["user_item_id"] = uid
        if entry["kind"] == "fork":
            entry["forked"] = bool(getattr(result, "forked", False))
            if getattr(result, "fork_mode", None) is not None:
                entry["fork_mode"] = result.fork_mode
            if getattr(result, "fork_reason", None) is not None:
                entry["fork_reason"] = result.fork_reason
            ptc = getattr(result, "parent_turn_count", None)
            if isinstance(ptc, int):
                entry["parent_turn_index"] = ptc
            anchor_id = getattr(result, "parent_anchor_item_id", None)
            if isinstance(anchor_id, int):
                entry["parent_anchor_item_id"] = anchor_id


def _render_turn_parts(messages: Sequence[Dict[str, Any]]) -> Tuple[str, Optional[str], str, List[dict]]:
    from agent_runtime.small_calls import render

    rendered = render(list(messages))
    system_part = rendered.system or None
    if rendered.system:
        text = f"[Task Instructions]\n{rendered.system}\n\n{rendered.text}".strip()
    else:
        text = rendered.text
    return text, system_part, rendered.text, list(rendered.images)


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


def _remove_trace_entry(pid: str, scope_key: str, entry: Dict[str, Any]) -> None:
    cleaned = normalize_scope_key(scope_key) or scope_key
    bucket = _trace_store.get((pid, cleaned))
    if not bucket:
        return
    try:
        bucket.remove(entry)
    except ValueError:
        pass


async def ask_parent(
    scope_key: str,
    messages: Sequence[Dict[str, Any]],
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = PARENT_TIMEOUT_SECONDS,
    expected_session_id: Optional[str] = None,
    allow_rollover: bool = True,
) -> str:
    """Run one sequential turn in the tab's parent ``fluent`` scoped chat."""
    pid = _profile(profile_id)
    key = (pid, scope_key)
    text, req_system, req_user, images = _render_turn_parts(messages)
    op, label = _resolve_call_meta("parent", req_system, req_user)
    expected_cid = _parse_chat_id_from_session(expected_session_id)
    deadline = time.monotonic() + max(0.0, float(timeout))

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _record_stale(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="parent",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=len(images),
            status="stale", error=msg, error_code="stale_session",
        ))

    def _record_timeout(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="parent",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=len(images),
            status="timeout", error=msg, error_code="timeout",
        ))

    lock = _scope_lock(pid, scope_key)
    wait_lock = _remaining()
    if wait_lock <= 0:
        msg = f"Fluent parent turn timed out before acquiring session lock ({timeout:g}s)."
        _record_timeout(msg)
        raise asyncio.TimeoutError(msg)
    try:
        await asyncio.wait_for(lock.acquire(), timeout=wait_lock)
    except asyncio.TimeoutError:
        msg = f"Fluent parent turn timed out waiting for session lock after {timeout:g}s."
        _record_timeout(msg)
        raise asyncio.TimeoutError(msg) from None

    try:
        if expected_session_id:
            left = _remaining()
            if left <= 0:
                msg = f"Fluent parent turn timed out during session setup after {timeout:g}s."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg)
            try:
                live = await asyncio.wait_for(live_session_id(scope_key, profile_id=pid, create=False), timeout=left)
            except asyncio.TimeoutError:
                msg = f"Fluent parent turn timed out during session setup after {timeout:g}s."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg) from None
            if live != expected_session_id:
                msg = f"Fluent session {scope_key!r} rolled over ({expected_session_id} -> {live})"
                _record_stale(msg)
                raise StaleSessionError(msg)
        if expected_session_id:
            if not _is_session_current_sync(pid, scope_key, expected_session_id):
                msg = f"Fluent session {scope_key!r} is no longer {expected_session_id}"
                _record_stale(msg)
                raise StaleSessionError(msg)
            pre_ver = _state_version.get(key, 0)
            left = _remaining()
            if left <= 0:
                msg = f"Fluent parent turn timed out during session lookup after {timeout:g}s."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg)
            try:
                chat_id = await asyncio.wait_for(scoped.chat_for(pid, KIND, scope_key), timeout=left)
            except asyncio.TimeoutError:
                msg = f"Fluent parent turn timed out during session lookup after {timeout:g}s."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg) from None
            if (
                _ending_count.get(key, 0) > 0
                or _state_version.get(key, 0) != pre_ver
                or chat_id is None
                or _is_fenced(key, chat_id)
                or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
            ):
                msg = f"Fluent session {scope_key!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
                # Attribute the stale call to the expected session, not a replacement chat.
                _record_stale(msg)
                raise StaleSessionError(msg)
            _observe_chat_id(pid, scope_key, chat_id)
        else:
            left = _remaining()
            if left <= 0:
                msg = f"Fluent parent turn timed out before opening session ({timeout:g}s)."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg)
            try:
                chat_id = await asyncio.wait_for(_open_unfenced_chat(pid, scope_key, project_id), timeout=left)
            except asyncio.TimeoutError:
                msg = f"Fluent parent turn timed out while opening session after {timeout:g}s."
                _record_timeout(msg)
                raise asyncio.TimeoutError(msg) from None
            except scoped.ScopeEnded as exc:
                msg = f"Fluent session {scope_key!r} ended before parent turn could open"
                _record_stale(msg)
                raise StaleSessionError(msg) from exc
            if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
                msg = f"Fluent session {scope_key!r} is ending before parent turn"
                _record_stale(msg, cid=chat_id if isinstance(chat_id, int) else None)
                raise StaleSessionError(msg)
            _observe_chat_id(pid, scope_key, chat_id)

        if isinstance(chat_id, int):
            cur_model_id = await _current_model_identity(pid, project_id)
            bound_model_id = _session_model_id.get((pid, scope_key, chat_id))
            if cur_model_id is not None:
                if bound_model_id is not None and bound_model_id != cur_model_id:
                    msg = f"Fluent session {scope_key!r} model switched ({bound_model_id} -> {cur_model_id})"
                    _record_stale(msg, cid=chat_id)
                    raise StaleSessionError(msg)
                _session_model_id.setdefault((pid, scope_key, chat_id), cur_model_id)

        incoming_tokens = context_budget.estimate_turn_input_tokens(text, image_count=len(images))
        tracker = _get_parent_tracker(pid, scope_key, chat_id, create=True)
        if tracker is not None:
            win, win_src = await context_budget.resolve_context_window(project_id=project_id, profile_id=pid)
            tracker.set_window(win, win_src)
            if allow_rollover and tracker.should_rollover(incoming_tokens):
                rolled_cid = await _rollover_parent_locked(
                    pid,
                    scope_key,
                    chat_id,
                    project_id=project_id,
                    incoming_tokens=incoming_tokens,
                )
                if rolled_cid is not None:
                    chat_id = rolled_cid
                    tracker = _get_parent_tracker(pid, scope_key, chat_id, create=True)

        turn_index = _mem_parent_turn_high_water(pid, scope_key, chat_id) + 1
        turn_timeout = _remaining()
        if turn_timeout <= 0:
            msg = f"Fluent parent turn timed out before execution after {timeout:g}s."
            _record_timeout(msg, cid=chat_id)
            raise asyncio.TimeoutError(msg)

        started_mono = time.monotonic()
        entry = _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="parent", chat_id=chat_id, op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=len(images),
            turn_index=turn_index, status="running",
        ))

        try:
            with scoped.with_turn_trace_id(entry["call_id"]):
                result = await asyncio.wait_for(
                    scoped.run_turn(pid, chat_id, text, timeout=turn_timeout),
                    timeout=turn_timeout,
                )
        except LookupError as exc:
            msg = f"Fluent session {scope_key!r} parent chat {chat_id} ended before turn execution"
            if entry.get("user_item_id") is None:
                entry["turn_index"] = None
            _finish_trace_entry(entry, started_mono, status="stale", error=msg, error_code="stale_session")
            raise StaleSessionError(msg) from exc
        except scoped.TurnFailed as exc:
            res = exc.result
            code = res.error_code or "llm_unavailable"
            status = "timeout" if (code in ("timeout", "timed_out") or res.outcome == "timeout") else "error"
            _finish_trace_entry(
                entry, started_mono, status=status,
                response_text=res.text or None,
                error=res.error or f"Fluent session turn failed ({res.outcome}).",
                error_code=code, result=res,
            )
            _raise_turn_error(exc)
        except asyncio.CancelledError:
            if entry.get("user_item_id") is None:
                entry["turn_index"] = None
            _finish_trace_entry(entry, started_mono, status="canceled", error="Cancelled", error_code="canceled")
            raise
        except asyncio.TimeoutError as exc:
            if entry.get("user_item_id") is None:
                entry["turn_index"] = None
            msg = str(exc) or f"Fluent parent turn timed out after {timeout:g}s."
            _finish_trace_entry(entry, started_mono, status="timeout", error=msg, error_code="timeout")
            raise
        except Exception as exc:
            if entry.get("user_item_id") is None:
                entry["turn_index"] = None
            _finish_trace_entry(
                entry, started_mono, status="error",
                error=str(exc) or type(exc).__name__, error_code=type(exc).__name__,
            )
            raise
        if tracker is not None:
            usage_dict = getattr(result, "usage", None)
            ctx_win = usage_dict.get("context_window") if isinstance(usage_dict, dict) else None
            tracker.record_turn(
                user_text=text,
                response_text=result.text,
                image_count=len(images),
                usage=usage_dict,
                context_window=ctx_win,
            )
            entry["context_tokens"] = tracker.current_tokens
            entry["context_budget"] = tracker.soft_budget
            entry["context_window"] = tracker.context_window
            entry["context_tokens_source"] = tracker.tokens_source
        _finish_trace_entry(entry, started_mono, status="completed", response_text=result.text, result=result)
        return result.text
    finally:
        lock.release()


async def ask_forked(
    scope_key: str,
    messages: Sequence[Dict[str, Any]],
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = FORK_TIMEOUT_SECONDS,
    system_prompt_override: Optional[str] = None,
    expected_session_id: Optional[str] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    include_parent_history: bool = True,
    use_message_system_prompt: bool = False,
) -> str:
    """Run an isolated, ephemeral single-turn fork off the tab's ``fluent`` parent chat.

    By default ``system_prompt_override`` is ``None`` so the fork inherits the
    parent chat's system prompt and KV cache prefix while receiving the
    task-specific instructions in its turn prompt. Stateless calls pass
    ``include_parent_history=False`` and ``use_message_system_prompt=True`` so
    the task's own system prompt goes in the system slot (shared across parallel
    calls via provider prompt caching) and no parent history is replayed.
    """
    pid = _profile(profile_id)
    key = (pid, scope_key)
    text, req_system, req_user, images = _render_turn_parts(messages)
    eff_system_prompt = system_prompt_override
    eff_text = text
    if use_message_system_prompt and req_system and eff_system_prompt is None:
        eff_system_prompt = req_system
        eff_text = req_user
    op, label = _resolve_call_meta("fork", req_system, req_user)
    expected_cid = _parse_chat_id_from_session(expected_session_id)
    deadline = time.monotonic() + max(0.0, float(timeout))

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _record_stale(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=len(images),
            system_prompt_override=eff_system_prompt,
            status="stale", error=msg, error_code="stale_session",
        ))

    def _record_timeout(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=len(images),
            system_prompt_override=eff_system_prompt,
            status="timeout", error=msg, error_code="timeout",
        ))

    if expected_session_id:
        if not _is_session_current_sync(pid, scope_key, expected_session_id):
            msg = f"Fluent session {scope_key!r} is no longer {expected_session_id}"
            _record_stale(msg)
            raise StaleSessionError(msg)
        pre_ver = _state_version.get(key, 0)
        left = _remaining()
        if left <= 0:
            msg = f"Fluent fork turn timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(scoped.chat_for(pid, KIND, scope_key), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent fork turn timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        if (
            _ending_count.get(key, 0) > 0
            or _state_version.get(key, 0) != pre_ver
            or chat_id is None
            or _is_fenced(key, chat_id)
            or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
        ):
            msg = f"Fluent session {scope_key!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
            # Attribute the stale call to the expected session, not a replacement chat.
            _record_stale(msg)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, scope_key, chat_id)
    else:
        left = _remaining()
        if left <= 0:
            msg = f"Fluent fork turn timed out before opening session ({timeout:g}s)."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(_open_unfenced_chat(pid, scope_key, project_id), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent fork turn timed out while opening session after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        except scoped.ScopeEnded as exc:
            msg = f"Fluent session {scope_key!r} ended before fork turn could open"
            _record_stale(msg)
            raise StaleSessionError(msg) from exc
        if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
            msg = f"Fluent session {scope_key!r} is ending before fork turn"
            _record_stale(msg, cid=chat_id if isinstance(chat_id, int) else None)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, scope_key, chat_id)

    fork_timeout = _remaining()
    if fork_timeout <= 0:
        msg = f"Fluent fork turn timed out before execution after {timeout:g}s."
        _record_timeout(msg, cid=chat_id)
        raise asyncio.TimeoutError(msg)
    started_mono = time.monotonic()
    entry = _append_trace_entry(pid, scope_key, _make_trace_entry(
        kind="fork", chat_id=chat_id, op=op, label=label,
        request_system=req_system, request_text=req_user, image_count=len(images),
        parent_turn_index=None,
        system_prompt_override=eff_system_prompt,
        status="running",
    ))
    try:
        result = await asyncio.wait_for(
            scoped.run_forked_turn(
                pid,
                chat_id,
                eff_text,
                images=images or None,
                system_prompt=eff_system_prompt,
                thinking=False,
                max_steps=1,
                max_tokens=max_tokens,
                temperature=temperature,
                include_parent_history=include_parent_history,
                timeout=fork_timeout,
            ),
            timeout=fork_timeout,
        )
    except LookupError as exc:
        msg = f"Fluent session {scope_key!r} parent chat {chat_id} ended before fork execution"
        _finish_trace_entry(entry, started_mono, status="stale", error=msg, error_code="stale_session")
        raise StaleSessionError(msg) from exc
    except scoped.TurnFailed as exc:
        res = exc.result
        code = res.error_code or "llm_unavailable"
        status = "timeout" if (code in ("timeout", "timed_out") or res.outcome == "timeout") else "error"
        _finish_trace_entry(
            entry, started_mono, status=status,
            response_text=res.text or None,
            error=res.error or f"Fluent fork turn failed ({res.outcome}).",
            error_code=code, result=res,
        )
        _raise_turn_error(exc)
    except asyncio.CancelledError:
        _finish_trace_entry(entry, started_mono, status="canceled", error="Cancelled", error_code="canceled")
        raise
    except asyncio.TimeoutError as exc:
        msg = str(exc) or f"Fluent fork turn timed out after {timeout:g}s."
        _finish_trace_entry(entry, started_mono, status="timeout", error=msg, error_code="timeout")
        raise
    except Exception as exc:
        _finish_trace_entry(
            entry, started_mono, status="error",
            error=str(exc) or type(exc).__name__, error_code=type(exc).__name__,
        )
        raise
    _finish_trace_entry(entry, started_mono, status="completed", response_text=result.text, result=result)
    return result.text


async def stream_forked(
    scope_key: str,
    messages: Sequence[Dict[str, Any]],
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = FORK_TIMEOUT_SECONDS,
    system_prompt_override: Optional[str] = None,
    expected_session_id: Optional[str] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    use_message_system_prompt: bool = True,
):
    """Stream text deltas from an isolated, tool-free fork off the tab's ``fluent`` chat.

    Raises ``llm_http.StreamUnsupported`` before yielding any delta when the chat's
    provider/driver doesn't stream, so callers like ``variants.write_turn`` fall back
    transparently to ``ask_forked``.
    """
    from llm_http import StreamUnsupported

    pid = _profile(profile_id)
    key = (pid, scope_key)
    text, req_system, req_user, images = _render_turn_parts(messages)
    if images:
        raise StreamUnsupported("images")
    eff_system_prompt = system_prompt_override
    eff_text = text
    if use_message_system_prompt and req_system and eff_system_prompt is None:
        eff_system_prompt = req_system
        eff_text = req_user
    op, label = _resolve_call_meta("fork", req_system, req_user)
    expected_cid = _parse_chat_id_from_session(expected_session_id)
    deadline = time.monotonic() + max(0.0, float(timeout))

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _record_stale(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=0,
            system_prompt_override=eff_system_prompt,
            status="stale", error=msg, error_code="stale_session",
        ))

    def _record_timeout(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, scope_key, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=label,
            request_system=req_system, request_text=req_user, image_count=0,
            system_prompt_override=eff_system_prompt,
            status="timeout", error=msg, error_code="timeout",
        ))

    if expected_session_id:
        if not _is_session_current_sync(pid, scope_key, expected_session_id):
            msg = f"Fluent session {scope_key!r} is no longer {expected_session_id}"
            _record_stale(msg)
            raise StaleSessionError(msg)
        pre_ver = _state_version.get(key, 0)
        left = _remaining()
        if left <= 0:
            msg = f"Fluent fork stream timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(scoped.chat_for(pid, KIND, scope_key), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent fork stream timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        if (
            _ending_count.get(key, 0) > 0
            or _state_version.get(key, 0) != pre_ver
            or chat_id is None
            or _is_fenced(key, chat_id)
            or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
        ):
            msg = f"Fluent session {scope_key!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
            _record_stale(msg)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, scope_key, chat_id)
    else:
        left = _remaining()
        if left <= 0:
            msg = f"Fluent fork stream timed out before opening session ({timeout:g}s)."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(_open_unfenced_chat(pid, scope_key, project_id), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent fork stream timed out while opening session after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        except scoped.ScopeEnded as exc:
            msg = f"Fluent session {scope_key!r} ended before fork stream could open"
            _record_stale(msg)
            raise StaleSessionError(msg) from exc
        if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
            msg = f"Fluent session {scope_key!r} is ending before fork stream"
            _record_stale(msg, cid=chat_id if isinstance(chat_id, int) else None)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, scope_key, chat_id)

    started_mono = time.monotonic()
    entry = _append_trace_entry(pid, scope_key, _make_trace_entry(
        kind="fork", chat_id=chat_id, op=op, label=label,
        request_system=req_system, request_text=req_user, image_count=0,
        parent_turn_index=None,
        system_prompt_override=eff_system_prompt,
        status="running",
    ))
    meta_out: Dict[str, Any] = {}
    chunks: List[str] = []
    collected_chars = 0
    yielded = False
    finished = False

    def _apply_meta() -> None:
        if meta_out.get("driver"):
            entry["driver"] = meta_out["driver"]
        if meta_out.get("model"):
            entry["model"] = meta_out["model"]
        entry["forked"] = bool(meta_out.get("forked", False))
        if meta_out.get("fork_mode") is not None:
            entry["fork_mode"] = meta_out["fork_mode"]
        if meta_out.get("fork_reason") is not None:
            entry["fork_reason"] = meta_out["fork_reason"]
        if meta_out.get("vendor_session_id"):
            entry["vendor_session_id"] = meta_out["vendor_session_id"]

    try:
        async with contextlib.aclosing(
            scoped.stream_forked_turn(
                pid,
                chat_id,
                eff_text,
                system_prompt=eff_system_prompt,
                thinking=False,
                max_tokens=max_tokens,
                temperature=temperature,
                meta_out=meta_out,
            )
        ) as stream:
            async for delta in stream:
                yielded = True
                if delta and collected_chars < _MAX_TRACE_TEXT_CHARS:
                    chunks.append(delta)
                    collected_chars += len(delta)
                yield delta
    except StreamUnsupported:
        if not yielded:
            _remove_trace_entry(pid, scope_key, entry)
        else:
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono, status="error",
                response_text="".join(chunks) or None,
                error="StreamUnsupported mid-stream", error_code="stream_unsupported",
            )
        finished = True
        raise
    except LookupError as exc:
        msg = f"Fluent session {scope_key!r} parent chat {chat_id} ended before fork stream"
        _apply_meta()
        _finish_trace_entry(entry, started_mono, status="stale", error=msg, error_code="stale_session")
        finished = True
        raise StaleSessionError(msg) from exc
    except scoped.TurnFailed as exc:
        res = exc.result
        code = res.error_code or "llm_unavailable"
        status = "timeout" if (code in ("timeout", "timed_out") or res.outcome == "timeout") else "error"
        _apply_meta()
        _finish_trace_entry(
            entry, started_mono, status=status,
            response_text="".join(chunks) or res.text or None,
            error=res.error or f"Fluent fork stream failed ({res.outcome}).",
            error_code=code, result=res,
        )
        finished = True
        _raise_turn_error(exc)
    except asyncio.CancelledError:
        _apply_meta()
        _finish_trace_entry(
            entry, started_mono, status="canceled",
            response_text="".join(chunks) or None,
            error="Cancelled", error_code="canceled",
        )
        finished = True
        raise
    except asyncio.TimeoutError as exc:
        msg = str(exc) or f"Fluent fork stream timed out after {timeout:g}s."
        _apply_meta()
        _finish_trace_entry(
            entry, started_mono, status="timeout",
            response_text="".join(chunks) or None,
            error=msg, error_code="timeout",
        )
        finished = True
        raise
    except Exception as exc:
        _apply_meta()
        _finish_trace_entry(
            entry, started_mono, status="error",
            response_text="".join(chunks) or None,
            error=str(exc) or type(exc).__name__, error_code=type(exc).__name__,
        )
        finished = True
        raise
    finally:
        if not finished:
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono,
                status="completed" if yielded else "canceled",
                response_text="".join(chunks) or None,
            )


async def stream_slot_fork(
    scope_key: str,
    pool_key: str,
    text: str,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    timeout: float = FORK_TIMEOUT_SECONDS,
    expected_session_id: Optional[str] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    op: str = "variant_write",
    label: Optional[str] = None,
    allow_whole_fallback: bool = True,
):
    """Stream text deltas for a persistent per-slot fork off the tab's ``fluent`` parent chat.

    Turn 1 forks natively off the parent chat with ``include_parent_history=True`` and
    no system-prompt override so provider prompt caches hit the parent's exact prefix.
    Turn 2+ ("More" / top-up) resumes the same forked thread without spawning a new fork.
    """
    from llm_http import StreamUnsupported

    pid = _profile(profile_id)
    cleaned = normalize_scope_key(scope_key) or scope_key
    key = (pid, cleaned)
    eff_label = label or op.replace("_", " ").title()
    expected_cid = _parse_chat_id_from_session(expected_session_id)
    deadline = time.monotonic() + max(0.0, float(timeout))

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _record_stale(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, cleaned, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=eff_label,
            request_system=None, request_text=text, image_count=0,
            system_prompt_override=None,
            status="stale", error=msg, error_code="stale_session",
        ))

    def _record_timeout(msg: str, cid: Optional[int] = None) -> None:
        _append_trace_entry(pid, cleaned, _make_trace_entry(
            kind="fork",
            chat_id=cid if cid is not None else expected_cid,
            op=op, label=eff_label,
            request_system=None, request_text=text, image_count=0,
            system_prompt_override=None,
            status="timeout", error=msg, error_code="timeout",
        ))

    if expected_session_id:
        if not _is_session_current_sync(pid, cleaned, expected_session_id):
            msg = f"Fluent session {cleaned!r} is no longer {expected_session_id}"
            _record_stale(msg)
            raise StaleSessionError(msg)
        pre_ver = _state_version.get(key, 0)
        left = _remaining()
        if left <= 0:
            msg = f"Fluent slot fork timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(scoped.chat_for(pid, KIND, cleaned), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent slot fork timed out during session lookup after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        if (
            _ending_count.get(key, 0) > 0
            or _state_version.get(key, 0) != pre_ver
            or chat_id is None
            or _is_fenced(key, chat_id)
            or (expected_session_id.startswith("chat:") and f"chat:{chat_id}" != expected_session_id)
        ):
            msg = f"Fluent session {cleaned!r} chat ended or changed ({expected_session_id} -> {chat_id!r})"
            _record_stale(msg)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, cleaned, chat_id)
    else:
        left = _remaining()
        if left <= 0:
            msg = f"Fluent slot fork timed out before opening session ({timeout:g}s)."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg)
        try:
            chat_id = await asyncio.wait_for(_open_unfenced_chat(pid, cleaned, project_id), timeout=left)
        except asyncio.TimeoutError:
            msg = f"Fluent slot fork timed out while opening session after {timeout:g}s."
            _record_timeout(msg)
            raise asyncio.TimeoutError(msg) from None
        except scoped.ScopeEnded as exc:
            msg = f"Fluent session {cleaned!r} ended before slot fork could open"
            _record_stale(msg)
            raise StaleSessionError(msg) from exc
        if chat_id is None or _ending_count.get(key, 0) > 0 or _is_fenced(key, chat_id):
            msg = f"Fluent session {cleaned!r} is ending before slot fork"
            _record_stale(msg, cid=chat_id if isinstance(chat_id, int) else None)
            raise StaleSessionError(msg)
        _observe_chat_id(pid, cleaned, chat_id)

    if isinstance(chat_id, int):
        cur_model_id = await _current_model_identity(pid, project_id)
        bound_model_id = _session_model_id.get((pid, cleaned, chat_id))
        if cur_model_id is not None:
            if bound_model_id is not None and bound_model_id != cur_model_id:
                msg = f"Fluent session {cleaned!r} model switched ({bound_model_id} -> {cur_model_id})"
                _record_stale(msg, cid=chat_id)
                raise StaleSessionError(msg)
            _session_model_id.setdefault((pid, cleaned, chat_id), cur_model_id)

    sid = expected_session_id or f"chat:{chat_id}"
    bucket = _slot_forks.setdefault((pid, cleaned, sid), {})
    fork_rec = bucket.get(pool_key)
    if fork_rec is None:
        fork_rec = {
            "fork_id": f"fork-{uuid.uuid4().hex[:8]}",
            "pool_key": pool_key,
            "lock": asyncio.Lock(),
            "driver": None,
            "vendor_session_id": None,
            "pydantic_messages": None,
            "cleanup_meta": None,
            "turn_count": 0,
            "fixed": "",
        }
        bucket[pool_key] = fork_rec

    slot_lock: asyncio.Lock = fork_rec["lock"]
    wait_lock = _remaining()
    if wait_lock <= 0:
        msg = f"Fluent slot fork timed out waiting for slot lock ({timeout:g}s)."
        _record_timeout(msg, cid=chat_id)
        raise asyncio.TimeoutError(msg)
    try:
        await asyncio.wait_for(slot_lock.acquire(), timeout=wait_lock)
    except asyncio.TimeoutError:
        msg = f"Fluent slot fork timed out waiting for slot lock after {timeout:g}s."
        _record_timeout(msg, cid=chat_id)
        raise asyncio.TimeoutError(msg) from None

    try:
        if expected_session_id and not _is_session_current_sync(pid, cleaned, expected_session_id):
            msg = f"Fluent session {cleaned!r} ended while waiting for slot fork lock"
            _record_stale(msg, cid=chat_id)
            raise StaleSessionError(msg)

        fork_tracker = _ensure_fork_tracker(pid, cleaned, chat_id, fork_rec)
        win, win_src = await context_budget.resolve_context_window(project_id=project_id, profile_id=pid)
        fork_tracker.set_window(win, win_src)
        incoming_tokens = context_budget.estimate_turn_input_tokens(text)
        pending_rollover = _pending_fork_rollover.pop((pid, cleaned, sid, pool_key), None)
        if pending_rollover is None and fork_tracker.should_rollover(incoming_tokens):
            reason = context_budget.format_rollover_reason(
                "fork",
                current_tokens=fork_tracker.current_tokens,
                incoming_tokens=incoming_tokens,
                budget=fork_tracker.soft_budget,
                window=fork_tracker.context_window,
            )
            old_fork_id = fork_rec.get("fork_id")
            meta = fork_rec.get("cleanup_meta")
            if isinstance(meta, dict):
                _schedule_fork_cleanup([meta])
            fork_rec["fork_id"] = f"fork-{uuid.uuid4().hex[:8]}"
            fork_rec["driver"] = None
            fork_rec["vendor_session_id"] = None
            fork_rec["pydantic_messages"] = None
            fork_rec["cleanup_meta"] = None
            fork_rec["turn_count"] = 0
            fork_rec["fixed"] = ""
            fork_rec.pop("context_tracker", None)
            fork_tracker = _ensure_fork_tracker(pid, cleaned, chat_id, fork_rec)
            fork_tracker.set_window(win, win_src)
            pending_rollover = {"from_fork_id": old_fork_id, "reason": reason}
            parent_tracker = _get_parent_tracker(pid, cleaned, chat_id, create=True)
            if parent_tracker is not None:
                parent_tracker.fork_rollover_count += 1

        resume_fork_id = fork_rec.get("vendor_session_id")
        fork_turn_index = int(fork_rec.get("turn_count") or 0) + 1
        started_mono = time.monotonic()
        entry = _append_trace_entry(pid, cleaned, _make_trace_entry(
            kind="fork", chat_id=chat_id, op=op, label=eff_label,
            request_system=None, request_text=text, image_count=0,
            parent_turn_index=None,
            fork_id=fork_rec["fork_id"],
            fork_turn_index=fork_turn_index,
            system_prompt_override=None,
            status="running",
            rollover_reason=(pending_rollover or {}).get("reason"),
            rolled_over_from_fork_id=(pending_rollover or {}).get("from_fork_id"),
        ))
        meta_out: Dict[str, Any] = {}
        chunks: List[str] = []
        collected_chars = 0
        total_response_chars = 0
        yielded = False
        finished = False
        tracker_recorded = False

        def _record_fork_usage() -> None:
            nonlocal tracker_recorded
            if tracker_recorded or not yielded:
                return
            tracker_recorded = True
            fork_tracker.record_turn(
                user_text=text,
                response_chars=total_response_chars,
                usage=meta_out.get("usage"),
                context_window=meta_out.get("context_window"),
            )
            entry["context_tokens"] = fork_tracker.current_tokens
            entry["context_budget"] = fork_tracker.soft_budget
            entry["context_window"] = fork_tracker.context_window
            entry["context_tokens_source"] = fork_tracker.tokens_source

        def _apply_meta() -> None:
            if meta_out.get("driver"):
                entry["driver"] = meta_out["driver"]
            if meta_out.get("model"):
                entry["model"] = meta_out["model"]
            entry["forked"] = bool(meta_out.get("forked", False))
            if meta_out.get("fork_mode") is not None:
                entry["fork_mode"] = meta_out["fork_mode"]
            if meta_out.get("fork_reason") is not None:
                entry["fork_reason"] = meta_out["fork_reason"]
            if meta_out.get("vendor_session_id"):
                entry["vendor_session_id"] = meta_out["vendor_session_id"]
            ptc = meta_out.get("parent_turn_count")
            if isinstance(ptc, int):
                entry["parent_turn_index"] = ptc
            anchor_id = meta_out.get("parent_anchor_item_id")
            if isinstance(anchor_id, int):
                entry["parent_anchor_item_id"] = anchor_id

        try:
            async with contextlib.aclosing(
                scoped.stream_persistent_fork(
                    pid,
                    chat_id,
                    text,
                    system_prompt=None,
                    resume_fork_id=resume_fork_id,
                    fork_state=fork_rec,
                    thinking=False,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    meta_out=meta_out,
                    allow_whole_fallback=allow_whole_fallback,
                )
            ) as stream:
                meta_applied = False
                async for delta in stream:
                    if not meta_applied and meta_out:
                        _apply_meta()
                        meta_applied = True
                    if delta:
                        yielded = True
                        total_response_chars += len(delta)
                        if collected_chars < _MAX_TRACE_TEXT_CHARS:
                            chunks.append(delta)
                            collected_chars += len(delta)
                    yield delta
            if yielded:
                fork_rec["turn_count"] = fork_turn_index
                _record_fork_usage()
        except StreamUnsupported:
            if not yielded:
                _remove_trace_entry(pid, cleaned, entry)
            else:
                _apply_meta()
                _finish_trace_entry(
                    entry, started_mono, status="error",
                    response_text="".join(chunks) or None,
                    error="StreamUnsupported mid-stream", error_code="stream_unsupported",
                )
            finished = True
            raise
        except LookupError as exc:
            msg = f"Fluent session {cleaned!r} parent chat {chat_id} ended before slot fork"
            _apply_meta()
            _finish_trace_entry(entry, started_mono, status="stale", error=msg, error_code="stale_session")
            finished = True
            raise StaleSessionError(msg) from exc
        except scoped.TurnFailed as exc:
            res = exc.result
            code = res.error_code or "llm_unavailable"
            status = "timeout" if (code in ("timeout", "timed_out") or res.outcome == "timeout") else "error"
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono, status=status,
                response_text="".join(chunks) or res.text or None,
                error=res.error or f"Fluent slot fork failed ({res.outcome}).",
                error_code=code, result=res,
            )
            finished = True
            _raise_turn_error(exc)
        except asyncio.CancelledError:
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono, status="canceled",
                response_text="".join(chunks) or None,
                error="Cancelled", error_code="canceled",
            )
            finished = True
            raise
        except asyncio.TimeoutError as exc:
            msg = str(exc) or f"Fluent slot fork timed out after {timeout:g}s."
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono, status="timeout",
                response_text="".join(chunks) or None,
                error=msg, error_code="timeout",
            )
            finished = True
            raise
        except Exception as exc:
            _apply_meta()
            _finish_trace_entry(
                entry, started_mono, status="error",
                response_text="".join(chunks) or None,
                error=str(exc) or type(exc).__name__, error_code=type(exc).__name__,
            )
            finished = True
            raise
        finally:
            if not finished:
                _apply_meta()
                if yielded:
                    if int(fork_rec.get("turn_count") or 0) < fork_turn_index:
                        fork_rec["turn_count"] = fork_turn_index
                    _record_fork_usage()
                _finish_trace_entry(
                    entry, started_mono,
                    status="completed" if yielded else "canceled",
                    response_text="".join(chunks) or None,
                )
            # If the scope ended while this fork was running, clean up any newly created vendor fork immediately.
            if not _is_session_current_sync(pid, cleaned, sid):
                meta = fork_rec.get("cleanup_meta")
                if isinstance(meta, dict):
                    _schedule_fork_cleanup([meta])
                    fork_rec["cleanup_meta"] = None
    finally:
        slot_lock.release()


def parent_ask(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
    op: Optional[str] = None,
    label: Optional[str] = None,
    allow_rollover: bool = True,
) -> Callable[..., Any]:
    """Return an ``Ask``-compatible callable routed to ``ask_parent``."""
    async def _ask(messages: Sequence[Dict[str, Any]], project_id: Optional[int] = None,
                   max_tokens: int = 1500, **extra: Any) -> str:
        kwargs: Dict[str, Any] = {
            "profile_id": profile_id,
            "project_id": project_id,
        }
        if not allow_rollover:
            import inspect
            sig = inspect.signature(ask_parent)
            if (
                "allow_rollover" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                kwargs["allow_rollover"] = False
        if session_id is not None:
            kwargs["expected_session_id"] = session_id
        if op is not None:
            with trace_call(op, label):
                return await ask_parent(scope_key, messages, **kwargs)
        return await ask_parent(scope_key, messages, **kwargs)
    return _ask


def forked_ask(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
    op: Optional[str] = None,
    label: Optional[str] = None,
    include_parent_history: bool = True,
    use_message_system_prompt: bool = False,
    stream: bool = False,
) -> Callable[..., Any]:
    """Return an ``Ask``-compatible callable routed to ``ask_forked`` (and optionally ``stream_forked``)."""
    async def _ask(messages: Sequence[Dict[str, Any]], project_id: Optional[int] = None,
                   max_tokens: int = 1500, **extra: Any) -> str:
        kwargs: Dict[str, Any] = {
            "profile_id": profile_id,
            "project_id": project_id,
            "max_tokens": max_tokens,
            "temperature": extra.get("temperature", 0.3),
            "include_parent_history": include_parent_history,
            "use_message_system_prompt": use_message_system_prompt,
        }
        if session_id is not None:
            kwargs["expected_session_id"] = session_id
        if op is not None:
            with trace_call(op, label):
                return await ask_forked(scope_key, messages, **kwargs)
        return await ask_forked(scope_key, messages, **kwargs)

    if stream:
        async def _stream(messages: Sequence[Dict[str, Any]], project_id: Optional[int] = None,
                          max_tokens: int = 1500, **extra: Any):
            kwargs: Dict[str, Any] = {
                "profile_id": profile_id,
                "project_id": project_id,
                "max_tokens": max_tokens,
                "temperature": extra.get("temperature", 0.3),
                "use_message_system_prompt": use_message_system_prompt,
            }
            if session_id is not None:
                kwargs["expected_session_id"] = session_id
            if op is not None:
                with trace_call(op, label):
                    async with contextlib.aclosing(stream_forked(scope_key, messages, **kwargs)) as inner:
                        async for delta in inner:
                            yield delta
            else:
                async with contextlib.aclosing(stream_forked(scope_key, messages, **kwargs)) as inner:
                    async for delta in inner:
                        yield delta

        _ask.stream = _stream  # type: ignore[attr-defined]
    return _ask


def _parse_item_metadata(item: Any) -> Dict[str, Any]:
    raw = getattr(item, "item_metadata", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _resolve_turn_item_id(
    item: Any,
    meta: Dict[str, Any],
) -> Tuple[bool, Optional[int]]:
    """Return ``(has_explicit_identity, user_item_id)`` for a persisted reply/error item."""
    for key in ("source_item_id", "user_item_id"):
        val = meta.get(key)
        if isinstance(val, int):
            return True, val
    parent_id = getattr(item, "parent_item_id", None)
    if isinstance(parent_id, int):
        return True, parent_id
    return False, None


def _reconstruct_db_turns(
    chat_id: int,
    items: Sequence[Any],
) -> List[Dict[str, Any]]:
    """Pair persisted user_message / assistant_message / error ChatItems into parent turn dicts."""
    turns: List[Dict[str, Any]] = []
    turns_by_item_id: Dict[int, Dict[str, Any]] = {}
    open_turns: List[Dict[str, Any]] = []
    last_unambiguous_turn: Optional[Dict[str, Any]] = None
    turn_idx = 0

    def _pick_target(item: Any, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal last_unambiguous_turn
        has_explicit, target_item_id = _resolve_turn_item_id(item, meta)
        if has_explicit:
            target = turns_by_item_id.get(target_item_id) if isinstance(target_item_id, int) else None
            if target is None:
                return None
            if target in open_turns:
                open_turns.remove(target)
            if not open_turns and turns and target is turns[-1]:
                last_unambiguous_turn = target
            elif open_turns:
                last_unambiguous_turn = None
            return target
        if len(open_turns) == 1 and turns and open_turns[0] is turns[-1]:
            target = open_turns.pop(0)
            last_unambiguous_turn = target
            return target
        if not open_turns and last_unambiguous_turn is not None and turns and last_unambiguous_turn is turns[-1]:
            return last_unambiguous_turn
        last_unambiguous_turn = None
        return None

    for item in items:
        itype = getattr(item, "item_type", None)
        if itype == "user_message":
            turn_idx += 1
            item_id = getattr(item, "id", None)
            meta = _parse_item_metadata(item)
            trace_call_id = meta.get("trace_call_id")
            req_text = getattr(item, "message_text", None) or ""
            op, label = _infer_call_meta("parent", None, req_text)
            started_iso = _iso_utc(getattr(item, "created_at", None))
            turn: Dict[str, Any] = {
                "call_id": f"db-{chat_id}-{item_id if item_id is not None else turn_idx}",
                "seq": None,
                "chat_id": chat_id,
                "kind": "parent",
                "op": op,
                "label": label,
                "status": "unknown",
                "turn_index": turn_idx,
                "parent_turn_index": None,
                "parent_anchor_item_id": None,
                "user_item_id": item_id,
                "trace_call_id": trace_call_id if isinstance(trace_call_id, str) and trace_call_id else None,
                "forked": False,
                "fork_mode": None,
                "fork_reason": None,
                "driver": None,
                "model": None,
                "vendor_session_id": None,
                "request_system": None,
                "request_text": _clip_trace_text(req_text),
                "system_prompt_override": None,
                "image_count": 0,
                "response_text": None,
                "error": None,
                "error_code": None,
                "started_at": started_iso,
                "ended_at": None,
                "duration_ms": None,
                "source": "db",
            }
            turns.append(turn)
            if isinstance(item_id, int):
                turns_by_item_id[item_id] = turn
            open_turns.append(turn)
            last_unambiguous_turn = None
        elif itype == "assistant_message":
            meta = _parse_item_metadata(item)
            reply = getattr(item, "message_text", None) or ""
            if meta.get("thinking_status") and not reply.strip():
                continue
            target = _pick_target(item, meta)
            if target is None:
                continue
            target["status"] = "completed"
            if reply:
                target["response_text"] = _clip_trace_text(reply)
            ended_dt = getattr(item, "created_at", None)
            if ended_dt is not None:
                target["ended_at"] = _iso_utc(ended_dt)
                if target["started_at"] and target["ended_at"]:
                    try:
                        s_dt = datetime.fromisoformat(target["started_at"].replace("Z", "+00:00"))
                        e_dt = datetime.fromisoformat(target["ended_at"].replace("Z", "+00:00"))
                        target["duration_ms"] = max(0, int((e_dt - s_dt).total_seconds() * 1000))
                    except ValueError:
                        pass
        elif itype == "error":
            meta = _parse_item_metadata(item)
            target = _pick_target(item, meta)
            if target is None:
                continue
            target["status"] = "error"
            target["error"] = _clip_trace_text(getattr(item, "message_text", None) or "Turn error")
            ended_dt = getattr(item, "created_at", None)
            if ended_dt is not None:
                target["ended_at"] = _iso_utc(ended_dt)
    return turns


def _summarize_session(
    *,
    chat_id: Optional[int],
    status: str,
    created_at: Optional[str],
    updated_at: Optional[str],
    touched_at: Optional[str],
    ended_at: Optional[str],
    project_id: Optional[int],
    model_slug: Optional[str],
    runtime_sessions: List[Dict[str, Any]],
    calls: List[Dict[str, Any]],
    context_snapshot: Optional[Dict[str, Any]] = None,
    system_text: Optional[str] = None,
) -> Dict[str, Any]:
    parent_count = sum(1 for c in calls if c.get("kind") == "parent")
    fork_count = sum(1 for c in calls if c.get("kind") == "fork")
    error_count = sum(1 for c in calls if c.get("status") in ("error", "timeout", "stale"))
    running_count = sum(1 for c in calls if c.get("status") == "running")
    has_reconstructed = any(c.get("source") == "db" for c in calls)

    driver: Optional[str] = None
    model: Optional[str] = model_slug
    for rs in reversed(runtime_sessions):
        if not driver and rs.get("driver"):
            driver = rs["driver"]
        if not model and rs.get("model"):
            model = rs["model"]
    for c in reversed(calls):
        if not driver and c.get("driver"):
            driver = c["driver"]
        if not model and c.get("model"):
            model = c["model"]

    snap = context_snapshot
    if snap is None and chat_id is not None:
        est = context_budget.estimate_tracker_from_calls(
            system_text if system_text is not None else system_prompt(),
            calls,
            model_slug=model,
        )
        snap = est.snapshot()
    if snap is None:
        snap = {
            "context_tokens": None,
            "context_budget": None,
            "context_window": None,
            "context_utilization": None,
            "context_tokens_source": None,
            "context_window_source": None,
            "rollover_reason": None,
            "rolled_over_from_chat_id": None,
            "rolled_over_to_chat_id": None,
            "fork_rollover_count": 0,
        }

    return {
        "chat_id": chat_id,
        "session_id": f"chat:{chat_id}" if chat_id is not None else "unassigned",
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
        "touched_at": touched_at,
        "ended_at": ended_at,
        "project_id": project_id,
        "driver": driver,
        "model": model,
        "parent_count": parent_count,
        "fork_count": fork_count,
        "error_count": error_count,
        "running_count": running_count,
        "has_reconstructed_turns": has_reconstructed,
        "context_tokens": snap.get("context_tokens"),
        "context_budget": snap.get("context_budget"),
        "context_window": snap.get("context_window"),
        "context_utilization": snap.get("context_utilization"),
        "context_tokens_source": snap.get("context_tokens_source"),
        "context_window_source": snap.get("context_window_source"),
        "rollover_reason": snap.get("rollover_reason"),
        "rolled_over_from_chat_id": snap.get("rolled_over_from_chat_id"),
        "rolled_over_to_chat_id": snap.get("rolled_over_to_chat_id"),
        "fork_rollover_count": snap.get("fork_rollover_count", 0),
        "runtime_sessions": runtime_sessions,
        "calls": calls,
    }


async def inspect_scope(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    limit_sessions: int = 20,
) -> Dict[str, Any]:
    """Strictly read-only inspection of a Fluent tab scope's sessions, parent turns, and forks.

    Never opens or creates a scoped chat and never mutates in-memory session caches.
    """
    cleaned = normalize_scope_key(scope_key)
    pid = _profile(profile_id)
    sys_prompt_text = system_prompt(pid)
    if not cleaned:
        return {
            "scope_key": "",
            "profile_id": pid,
            "system_prompt": sys_prompt_text,
            "live_session_id": None,
            "live_chat_id": None,
            "sessions": [],
        }

    key = (pid, cleaned)
    limit = max(1, int(limit_sessions))
    chats: List[Any] = []
    rs_by_chat: Dict[int, List[Dict[str, Any]]] = {}
    items_by_chat: Dict[int, List[Any]] = {}
    db_available = False

    try:
        from sqlalchemy import select
        from database import Chat, ChatItem, RuntimeSession
        from database_registry import get_database_registry

        db = get_database_registry().get_database(pid)
        async with db.async_session_maker() as db_session:
            db_available = True
            chats = list((await db_session.execute(
                select(Chat)
                .where(Chat.scope_kind == KIND, Chat.scope_key == cleaned)
                .order_by(Chat.id.desc())
                .limit(limit)
            )).scalars().all())
            chat_ids = [c.id for c in chats]
            if chat_ids:
                rs_rows = (await db_session.execute(
                    select(RuntimeSession)
                    .where(RuntimeSession.chat_id.in_(chat_ids))
                    .order_by(RuntimeSession.id.asc())
                )).scalars().all()
                for rs in rs_rows:
                    rs_by_chat.setdefault(rs.chat_id, []).append({
                        "id": rs.id,
                        "driver": rs.driver,
                        "model": rs.model,
                        "vendor_session_id": rs.vendor_session_id,
                        "state": rs.state,
                        "created_at": _iso_utc(rs.created_at),
                        "updated_at": _iso_utc(rs.updated_at),
                    })
                item_rows = (await db_session.execute(
                    select(ChatItem)
                    .where(
                        ChatItem.chat_id.in_(chat_ids),
                        ChatItem.item_type.in_(("user_message", "assistant_message", "error")),
                    )
                    .order_by(ChatItem.id.asc())
                )).scalars().all()
                floors = {c.id: scoped.history_floor(c) for c in chats}
                for item in item_rows:
                    if item.id > floors.get(item.chat_id, 0):
                        items_by_chat.setdefault(item.chat_id, []).append(item)
    except Exception:  # noqa: BLE001 - fallback cleanly to memory-only in unit tests without DB
        db_available = False

    # Snapshot in-memory trace entries AFTER DB reads so any parent turn committed
    # during the DB query already carries its user_item_id and merges without duplicates.
    mem_entries = [dict(e) for e in _trace_store.get(key, ())]
    mem_by_chat: Dict[Optional[int], List[Dict[str, Any]]] = {}
    for entry in mem_entries:
        mem_by_chat.setdefault(entry.get("chat_id"), []).append(entry)

    sessions_out: List[Dict[str, Any]] = []
    seen_chat_ids: set[Optional[int]] = set()
    live_chat_id: Optional[int] = None

    for chat in chats:
        cid = chat.id
        seen_chat_ids.add(cid)
        is_live = chat.deleted_at is None and not _is_fenced(key, cid)
        if is_live and live_chat_id is None:
            live_chat_id = cid

        db_turns = _reconstruct_db_turns(cid, items_by_chat.get(cid, ()))
        item_id_to_turn_index: Dict[int, int] = {}

        mem_calls = mem_by_chat.get(cid, [])
        mem_parent_by_call_id: Dict[str, Dict[str, Any]] = {}
        mem_parent_by_item_id: Dict[int, Dict[str, Any]] = {}
        for entry in mem_calls:
            if entry.get("kind") == "parent":
                cid_str = entry.get("call_id")
                if isinstance(cid_str, str) and cid_str:
                    mem_parent_by_call_id[cid_str] = entry
                uid = entry.get("user_item_id")
                if isinstance(uid, int):
                    mem_parent_by_item_id[uid] = entry

        merged_calls: List[Dict[str, Any]] = []
        matched_mem_ids: set[int] = set()
        for db_turn in db_turns:
            uid = db_turn.pop("user_item_id", None)
            trace_cid = db_turn.pop("trace_call_id", None)
            if isinstance(uid, int):
                item_id_to_turn_index[uid] = db_turn["turn_index"]
            mem_match = None
            if isinstance(trace_cid, str) and trace_cid:
                mem_match = mem_parent_by_call_id.get(trace_cid)
            if mem_match is None and isinstance(uid, int):
                mem_match = mem_parent_by_item_id.get(uid)
            if mem_match is not None and id(mem_match) not in matched_mem_ids:
                matched_mem_ids.add(id(mem_match))
                combined = dict(mem_match)
                combined["turn_index"] = db_turn["turn_index"]
                if isinstance(uid, int) and combined.get("user_item_id") is None:
                    combined["user_item_id"] = uid
                combined["source"] = "memory+db"
                if combined.get("response_text") is None and db_turn.get("response_text") is not None:
                    combined["response_text"] = db_turn["response_text"]
                merged_calls.append(combined)
            else:
                merged_calls.append(db_turn)

        for entry in mem_calls:
            if id(entry) in matched_mem_ids:
                continue
            copied = dict(entry)
            if copied.get("kind") == "parent" and copied.get("user_item_id") is None and copied.get("status") != "running":
                copied["turn_index"] = None
            anchor_id = copied.get("parent_anchor_item_id")
            if copied.get("kind") == "fork" and isinstance(anchor_id, int) and anchor_id in item_id_to_turn_index:
                copied["parent_turn_index"] = item_id_to_turn_index[anchor_id]
            merged_calls.append(copied)

        merged_calls.sort(key=lambda c: (
            c.get("started_at") or "",
            c.get("seq") if isinstance(c.get("seq"), int) else 0,
            c.get("turn_index") if isinstance(c.get("turn_index"), int) else 0,
        ))

        mem_tracker = _parent_trackers.get((pid, cleaned, cid))
        sessions_out.append(_summarize_session(
            chat_id=cid,
            status="live" if is_live else "ended",
            created_at=_iso_utc(chat.created_at),
            updated_at=_iso_utc(chat.updated_at),
            touched_at=_iso_utc(chat.scope_touched_at),
            ended_at=_iso_utc(chat.deleted_at),
            project_id=chat.project_id,
            model_slug=chat.model_slug,
            runtime_sessions=rs_by_chat.get(cid, []),
            calls=merged_calls,
            context_snapshot=mem_tracker.snapshot() if mem_tracker is not None else None,
            system_text=sys_prompt_text,
        ))

    # Include any in-memory-only calls (e.g. unit tests without DB or pre-open stale calls),
    # skipping older chats already excluded by the DB session limit.
    oldest_db_chat_id = min((c.id for c in chats), default=None) if (db_available and len(chats) >= limit) else None
    for cid, mem_calls in sorted(
        ((k, v) for k, v in mem_by_chat.items() if k not in seen_chat_ids),
        key=lambda kv: (kv[0] is None, -(kv[0] or 0)),
    ):
        if oldest_db_chat_id is not None and cid is not None and cid < oldest_db_chat_id:
            continue
        sorted_calls = sorted(mem_calls, key=lambda c: (c.get("started_at") or "", c.get("seq") or 0))
        is_live = (
            not db_available
            and cid is not None
            and _last_chat_id.get(key) == cid
            and not _is_fenced(key, cid)
        )
        if is_live and live_chat_id is None:
            live_chat_id = cid
        mem_tracker = _parent_trackers.get((pid, cleaned, cid)) if isinstance(cid, int) else None
        sessions_out.append(_summarize_session(
            chat_id=cid,
            status="live" if is_live else ("unassigned" if cid is None else "ended"),
            created_at=sorted_calls[0].get("started_at") if sorted_calls else None,
            updated_at=sorted_calls[-1].get("ended_at") or sorted_calls[-1].get("started_at") if sorted_calls else None,
            touched_at=None,
            ended_at=None,
            project_id=None,
            model_slug=None,
            runtime_sessions=[],
            calls=sorted_calls,
            context_snapshot=mem_tracker.snapshot() if mem_tracker is not None else None,
            system_text=sys_prompt_text,
        ))

    # Live session first, then newest chat_id first; apply limit_sessions to chat sessions
    # and keep the pre-session/unassigned bucket (chat_id is None) explicitly after them.
    chat_sessions = [s for s in sessions_out if s["chat_id"] is not None]
    unassigned_sessions = [s for s in sessions_out if s["chat_id"] is None]
    chat_sessions.sort(key=lambda s: (
        0 if s["status"] == "live" else 1,
        -(s["chat_id"] if isinstance(s["chat_id"], int) else -1),
    ))
    sessions_out = chat_sessions[:limit] + unassigned_sessions

    return {
        "scope_key": cleaned,
        "profile_id": pid,
        "system_prompt": sys_prompt_text,
        "live_session_id": f"chat:{live_chat_id}" if live_chat_id is not None else None,
        "live_chat_id": live_chat_id,
        "sessions": sessions_out,
    }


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


async def end_all_sessions(
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    broadcast: bool = True,
    reason: str = "model_changed",
) -> List[str]:
    """End all live ``fluent`` scoped chats for ``profile_id`` (optionally filtered to ``project_id``).

    Used when the Fast/tool_assistant model changes so open ToolView tabs cleanly reload Fluent
    on the new model/provider instead of porting conversation history across providers.
    """
    pid = _profile(profile_id)
    scopes: set[str] = set()

    try:
        from sqlalchemy import select
        from database import Chat
        from database_registry import get_database_registry

        db = get_database_registry().get_database(pid)
        async with db.async_session_maker() as db_sess:
            stmt = select(Chat.scope_key).where(
                Chat.scope_kind == KIND,
                Chat.deleted_at.is_(None),
                Chat.scope_key.is_not(None),
            )
            if project_id is not None:
                stmt = stmt.where(Chat.project_id == project_id)
            rows = (await db_sess.execute(stmt)).scalars().all()
            for sk in rows:
                cleaned = normalize_scope_key(sk)
                if cleaned:
                    scopes.add(cleaned)
    except Exception:
        pass

    if project_id is None:
        for store in (_last_chat_id,):
            for p, sk in list(store.keys()):
                if p == pid and sk:
                    scopes.add(sk)
        for store in (_parse_states, _slot_forks, _reader_cache, _ages_cache, _input_roles):
            for p, sk, _ in list(store.keys()):
                if p == pid and sk:
                    scopes.add(sk)

    ended: List[str] = []
    for sk in sorted(scopes):
        try:
            await end_session(sk, profile_id=pid)
            ended.append(sk)
        except Exception as exc:
            log.warning("[fluent_session] failed to end scope=%s during %s: %s", sk, reason, exc)

    if broadcast:
        try:
            from utils.websocket import ws_manager
            await ws_manager.broadcast(
                "fluent_model_changed",
                {"profile_id": pid, "project_id": project_id, "reason": reason},
                profile_id=pid,
            )
        except Exception:
            pass

    return ended


def reset() -> None:
    """Tests: forget in-memory session state, traces, and locks."""
    for task in list(_suggest_tasks.values()):
        if not task.done():
            _canceled_suggest_tasks.add(task)
            task.cancel()
    for st in list(_parse_states.values()):
        for t in list(getattr(st, "inflight", {}).values()):
            if not t.done():
                t.cancel()
    cleanup_metas: List[dict] = []
    for bucket in list(_slot_forks.values()):
        for rec in bucket.values():
            meta = rec.get("cleanup_meta")
            if isinstance(meta, dict):
                cleanup_metas.append(meta)
    if cleanup_metas:
        _schedule_fork_cleanup(cleanup_metas)
    _suggest_tasks.clear()
    _suggest_task_chat.clear()
    _canceled_suggest_tasks.clear()
    _parent_locks.clear()
    _input_roles.clear()
    _reader_cache.clear()
    _ages_cache.clear()
    _parse_states.clear()
    _slot_forks.clear()
    _session_epochs.clear()
    _teardown_epochs.clear()
    _state_version.clear()
    _ending_count.clear()
    _last_chat_id.clear()
    _fenced_chat_ids.clear()
    _recovery_locks.clear()
    _trace_store.clear()
    _parent_trackers.clear()
    _rollover_forward.clear()
    _pending_fork_rollover.clear()
    _session_model_id.clear()
    _verified_chats.clear()


__all__ = [
    "KIND",
    "SEED",
    "SYSTEM_PROMPT",
    "SessionCache",
    "StaleSessionError",
    "ages_cache",
    "ask_forked",
    "ask_parent",
    "cancel_suggest_scope",
    "clear_scope_state",
    "end_all_sessions",
    "end_session",
    "forked_ask",
    "get_input_roles",
    "inspect_scope",
    "is_ending",
    "is_session_live",
    "is_session_live_sync",
    "live_session_id",
    "normalize_scope_key",
    "parent_ask",
    "parent_context_tracker",
    "parse_state",
    "reader_cache",
    "record_input_roles",
    "reset",
    "rollover_parent_if_needed",
    "rollover_slot_fork_if_needed",
    "rollover_target",
    "run_scoped_suggest",
    "scope_epoch",
    "scope_generation",
    "slot_fork_state",
    "stream_forked",
    "stream_slot_fork",
    "system_prompt",
    "trace_call",
]
