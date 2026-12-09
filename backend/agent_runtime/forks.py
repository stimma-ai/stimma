"""Session forks: deferred native chat branches and parallel ephemeral subagent turns.

Two ways a session forks off a parent chat:

1. **Persistent chat branch** (user clicked Branch / Fork):
   ``prepare_branch_fork`` records a ``pending_fork`` row on the branched chat
   pointing at the source chat's vendor session (or inheriting an untouched
   branch's pending fork). Nothing touches vendor files or spawns a harness
   until the branched chat's first real turn. At attach time, ``decide_pending``
   verifies same driver, same binding, unchanged history revision, idle source
   actor, and driver-specific anchor validity:
   - **Claude**: ``materialize_claude_fork`` copies and remaps the source JSONL
     into the branched chat's project folder (with optional mid-chat truncation
     via ``up_to_message_id`` and updated ``cwd``), and the turn resumes that
     new session ID.
   - **Antigravity (ACP)**: ``AcpSession`` runs ``session/fork`` at head on the
     same store; mid-chat or unsupported/failed fork falls back cleanly to
     portable ``seeding.seed_text``.
   - **In-process (``pydantic_ai``)**: history is rebuilt from the copied
     ``ChatItem`` rows directly, so pending fork rows are simply expired.

2. **Programmatic parallel ephemeral forked turns** (``run_forked_turn``):
   Runs an isolated single-turn fork off a parent chat without mutating parent
   ``ChatItem`` rows, parent ``RuntimeSession`` rows, or parent actor state.
   Multiple forks can run concurrently in parallel (respecting ``plan_pacing``
   holds without the small-call concurrency=2 cap):
   - **Claude**: ``resume=parent_id, fork=True, persist=False`` (in-memory fork,
     zero leftover files; falls back to seeded fresh ephemeral session if the
     parent is busy, unpersisted, or stale).
   - **Antigravity (ACP)**: ``session/fork`` with ``persist=False`` (cleans up
     only the fork's conversation on close; falls back to seeded ``session/new``
     if busy/unsupported/failed).
   - **In-process (``pydantic_ai``)**: read-only snapshot of parent ``ChatItem``
     history keeping ``session_id=f"chat-{parent_chat_id}"`` for KV-cache
     prefix affinity.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from sqlalchemy import select

from core.logging import get_logger

from . import context_block, errors, hosts, plan_pacing, prompts, seeding, sessions
from .drivers import base as ev
from .mcp.grants import grants
from .routing import chat_route

log = get_logger(__name__)

# Who each persistent Antigravity fork session ran as (its sign-in, or a key's digest). The forks that
# resume by id are kept in memory too, so this lives exactly as long as they do.
_AGY_FORK_IDENTITY: dict[str, Optional[str]] = {}

FORK_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True)
class ForkSource:
    """Serialized origin metadata stored on a ``pending_fork`` RuntimeSession row."""

    source_chat_id: int
    source_session_id: str
    source_binding: str
    source_cwd: str
    at_head: bool
    source_revision: Optional[str] = None
    source_prompt_marker: Optional[str] = None
    up_to_message_id: Optional[str] = None
    source_transcript_path: Optional[str] = None
    source_store: Optional[dict[str, Any]] = None

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "source_chat_id": self.source_chat_id,
            "source_session_id": self.source_session_id,
            "source_binding": self.source_binding,
            "source_cwd": self.source_cwd,
            "at_head": self.at_head,
        }
        if self.source_revision:
            payload["source_revision"] = self.source_revision
        if self.source_prompt_marker:
            payload["source_prompt_marker"] = self.source_prompt_marker
        if self.up_to_message_id:
            payload["up_to_message_id"] = self.up_to_message_id
        if self.source_transcript_path:
            payload["source_transcript_path"] = self.source_transcript_path
        if self.source_store is not None:
            payload["source_store"] = self.source_store
        return json.dumps(payload, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: Optional[str]) -> Optional["ForkSource"]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        chat_id = data.get("source_chat_id")
        session_id = data.get("source_session_id")
        binding = data.get("source_binding")
        cwd = data.get("source_cwd")
        if not isinstance(chat_id, int) or not isinstance(session_id, str) or not session_id:
            return None
        if not isinstance(binding, str) or not binding or not isinstance(cwd, str):
            return None
        store = data.get("source_store")
        prompt_marker = data.get("source_prompt_marker")
        return cls(
            source_chat_id=chat_id,
            source_session_id=session_id,
            source_binding=binding,
            source_cwd=cwd,
            at_head=bool(data.get("at_head")),
            source_revision=str(data["source_revision"]) if data.get("source_revision") else None,
            source_prompt_marker=str(prompt_marker) if isinstance(prompt_marker, str) and prompt_marker else None,
            up_to_message_id=str(data["up_to_message_id"]) if data.get("up_to_message_id") else None,
            source_transcript_path=str(data["source_transcript_path"]) if data.get("source_transcript_path") else None,
            source_store=store if isinstance(store, dict) else None,
        )


@dataclass(frozen=True)
class ForkDecision:
    """Result of evaluating a ``pending_fork`` row at first-turn attach time."""

    mode: Literal["native_fork", "portable_context"]
    reason: str
    source_session_id: Optional[str] = None
    source_cwd: Optional[str] = None
    source_transcript_path: Optional[str] = None
    up_to_message_id: Optional[str] = None


# -- pending_fork DB helpers -----------------------------------------------------------------


async def pending(session, chat_id: int, *, driver: Optional[str] = None):
    """Latest unmaterialized ``pending_fork`` RuntimeSession row for ``chat_id``."""
    from database import RuntimeSession

    query = select(RuntimeSession).where(
        RuntimeSession.chat_id == chat_id,
        RuntimeSession.state == "pending_fork",
        RuntimeSession.deleted_at.is_(None),
    )
    if driver is not None:
        query = query.where(RuntimeSession.driver == driver)
    return (await session.execute(query.order_by(RuntimeSession.id.desc()).limit(1))).scalar_one_or_none()


async def current_source_revision(session, pending_row) -> Optional[str]:
    """Current history revision of ``pending_row``'s source chat, or ``None`` if gone."""
    from database import Chat

    if pending_row is None:
        return None
    src = ForkSource.from_json(pending_row.fork_source)
    if src is None:
        return None
    source_chat = await session.get(Chat, src.source_chat_id)
    if source_chat is None or source_chat.deleted_at is not None:
        return None
    return seeding.revision(await seeding.history(session, src.source_chat_id))


async def expire_pending(session, chat_id: int) -> int:
    """Close any unmaterialized ``pending_fork`` rows for ``chat_id`` (caller commits)."""
    from database import RuntimeSession

    rows = (await session.execute(select(RuntimeSession).where(
        RuntimeSession.chat_id == chat_id,
        RuntimeSession.state == "pending_fork",
        RuntimeSession.deleted_at.is_(None),
    ))).scalars().all()
    for row in rows:
        row.state = "closed"
        row.fork_source = None
    return len(rows)


def decide_pending(
    pending_row,
    *,
    driver: str,
    bind: str,
    revision: str,
    profile_id: str,
    store=None,
    source_current_revision: Optional[str] = None,
    source_current_prompt_marker: Optional[str] = None,
    source_prompt_active: bool = False,
) -> ForkDecision:
    """Decide whether a ``pending_fork`` row can fork natively or must fall back to portable seeding."""
    if pending_row is None or pending_row.state != "pending_fork":
        return ForkDecision(mode="portable_context", reason="no_pending_fork")
    src = ForkSource.from_json(pending_row.fork_source)
    if src is None:
        return ForkDecision(mode="portable_context", reason="invalid_fork_source")
    if pending_row.driver != driver:
        return ForkDecision(mode="portable_context", reason="driver_changed")
    if pending_row.binding != bind or src.source_binding != bind:
        return ForkDecision(mode="portable_context", reason="binding_changed")
    if pending_row.transcript_revision != revision:
        return ForkDecision(mode="portable_context", reason="history_changed")

    from .actor import actors
    source_actor = actors.existing(profile_id, src.source_chat_id)
    if source_actor is not None and source_actor.running:
        return ForkDecision(mode="portable_context", reason="source_busy")

    source_unchanged = (
        src.source_revision is not None
        and source_current_revision is not None
        and source_current_revision == src.source_revision
    )

    if driver == "claude":
        if src.up_to_message_id:
            # Always pin to the captured assistant UUID so later turns on the source
            # chat never leak into the forked transcript.
            return ForkDecision(
                mode="native_fork",
                reason="ok",
                source_session_id=src.source_session_id,
                source_cwd=src.source_cwd,
                source_transcript_path=src.source_transcript_path,
                up_to_message_id=src.up_to_message_id,
            )
        if not src.at_head:
            return ForkDecision(mode="portable_context", reason="no_mid_chat_anchor")
        if not source_unchanged:
            return ForkDecision(mode="portable_context", reason="source_changed")
        return ForkDecision(
            mode="native_fork",
            reason="ok",
            source_session_id=src.source_session_id,
            source_cwd=src.source_cwd,
            source_transcript_path=src.source_transcript_path,
            up_to_message_id=None,
        )

    if driver == "antigravity":
        if not src.at_head:
            return ForkDecision(mode="portable_context", reason="acp_mid_chat_unsupported")
        if source_prompt_active:
            return ForkDecision(mode="portable_context", reason="source_busy")
        if not source_unchanged:
            return ForkDecision(mode="portable_context", reason="source_changed")
        if (
            src.source_prompt_marker is not None
            and source_current_prompt_marker is not None
            and source_current_prompt_marker != src.source_prompt_marker
        ):
            return ForkDecision(mode="portable_context", reason="source_changed")
        if store is not None and src.source_store is not None:
            from .drivers.acp import Store
            src_store = Store.from_json(json.dumps(src.source_store))
            if src_store is None or src_store.key() != store.key():
                return ForkDecision(mode="portable_context", reason="store_changed")
        return ForkDecision(
            mode="native_fork",
            reason="ok",
            source_session_id=src.source_session_id,
        )

    return ForkDecision(mode="portable_context", reason="driver_unsupported")


# -- recording pending forks during chat branching -------------------------------------------


def _claude_anchor(prefix_history: list, source_session_id: str) -> Optional[str]:
    """Return the Claude assistant message UUID at the end of ``prefix_history``, if anchored."""
    for item in reversed(prefix_history):
        if item.item_type == "assistant_message" and not (item.message_text or "").strip():
            continue
        if item.item_type != "assistant_message":
            return None
        try:
            meta = json.loads(item.item_metadata or "{}") if isinstance(item.item_metadata, str) else (item.item_metadata or {})
        except (TypeError, ValueError):
            return None
        anchor = meta.get("driver_anchor")
        if isinstance(anchor, dict) and anchor.get("session") == source_session_id and anchor.get("assistant_uuid"):
            return str(anchor["assistant_uuid"])
        return None
    return None


def _claude_transcript_path(row, session_id: str) -> Optional[str]:
    try:
        listed = json.loads(row.transcript_files or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(listed, list):
        return None
    suffix = f"{session_id}.jsonl"
    for raw in listed:
        if isinstance(raw, str) and Path(raw).name == suffix:
            return raw
    return None


async def prepare_branch_fork(
    session,
    *,
    source_chat,
    branched_chat,
    source_items: list,
    copied_items: list,
    at_head: bool,
):
    """Record a deferred ``pending_fork`` RuntimeSession on ``branched_chat`` when eligible.

    Called inside ``branch_chat`` before commit. Does not touch vendor files or
    spawn processes. Returns the created ``RuntimeSession`` row or ``None``.
    """
    from database import RuntimeSession

    from .tool_calls import execution_workspace_dir

    copied_history = [i for i in copied_items if i.item_type in seeding.HISTORY_TYPES]
    source_prefix_history = [i for i in source_items if i.item_type in seeding.HISTORY_TYPES]
    if not copied_history:
        return None

    source_all_history = await seeding.history(session, source_chat.id)
    source_all_rev = seeding.revision(source_all_history)

    # Prefer the latest active persistent harness session on the source chat.
    source_row = (await session.execute(select(RuntimeSession).where(
        RuntimeSession.chat_id == source_chat.id,
        RuntimeSession.driver.in_(("claude", "antigravity")),
        RuntimeSession.state == "active",
        RuntimeSession.persist.is_(True),
        RuntimeSession.vendor_session_id.is_not(None),
        RuntimeSession.deleted_at.is_(None),
    ).order_by(RuntimeSession.id.desc()).limit(1))).scalar_one_or_none()

    if source_row is not None:
        if source_row.transcript_revision != source_all_rev:
            return None
        source_driver = source_row.driver
        source_model = source_row.model
        source_binding = source_row.binding or ""
        source_session_id = source_row.vendor_session_id or ""
        source_chat_id = source_chat.id
        source_cwd = str(execution_workspace_dir(source_chat))
        source_revision = source_all_rev
        source_prompt_marker: Optional[str] = None
        if source_driver == "antigravity":
            from .drivers.acp import session_prompt_marker
            marker, inflight = session_prompt_marker(source_session_id)
            if inflight:
                return None
            source_prompt_marker = marker
        source_transcript_path = _claude_transcript_path(source_row, source_session_id) if source_driver == "claude" else None
        source_store: Optional[dict[str, Any]] = None
        if source_driver == "antigravity" and source_row.transcript_files:
            try:
                parsed = json.loads(source_row.transcript_files)
                if isinstance(parsed, dict):
                    source_store = parsed
            except (TypeError, ValueError):
                source_store = None
        effective_at_head = at_head
        up_to = _claude_anchor(source_prefix_history, source_session_id) if source_driver == "claude" else None
    else:
        # Chained branch off an untouched branch: inherit its pending fork if intact.
        pending_src = await pending(session, source_chat.id)
        if pending_src is None or pending_src.transcript_revision != source_all_rev:
            return None
        prev = ForkSource.from_json(pending_src.fork_source)
        if prev is None:
            return None
        source_driver = pending_src.driver
        source_model = pending_src.model
        source_binding = pending_src.binding or prev.source_binding
        source_session_id = prev.source_session_id
        source_chat_id = prev.source_chat_id
        source_cwd = prev.source_cwd
        source_revision = prev.source_revision
        source_prompt_marker = prev.source_prompt_marker
        source_transcript_path = prev.source_transcript_path
        source_store = prev.source_store
        effective_at_head = prev.at_head and at_head
        if at_head:
            up_to = prev.up_to_message_id
        else:
            up_to = _claude_anchor(source_prefix_history, source_session_id) if source_driver == "claude" else None

    if not source_session_id or not source_binding:
        return None
    if source_driver == "antigravity" and not effective_at_head:
        return None
    if source_driver == "claude" and not effective_at_head and not up_to:
        return None

    fork_src = ForkSource(
        source_chat_id=source_chat_id,
        source_session_id=source_session_id,
        source_binding=source_binding,
        source_cwd=source_cwd,
        at_head=effective_at_head,
        source_revision=source_revision,
        source_prompt_marker=source_prompt_marker,
        up_to_message_id=up_to,
        source_transcript_path=source_transcript_path,
        source_store=source_store,
    )
    row = RuntimeSession(
        chat_id=branched_chat.id,
        driver=source_driver,
        model=source_model,
        binding=source_binding,
        persist=True,
        transcript_revision=seeding.revision(copied_history),
        state="pending_fork",
        fork_source=fork_src.to_json(),
    )
    session.add(row)
    return row


# -- Claude transcript materialization -------------------------------------------------------


def materialize_claude_fork(
    *,
    config_dir: str,
    source_session_id: str,
    source_cwd: str,
    target_cwd: str,
    up_to_message_id: Optional[str] = None,
    source_transcript_path: Optional[str] = None,
    title: Optional[str] = None,
) -> tuple[str, list[str]]:
    """Fork a Claude Code JSONL transcript into ``target_cwd``'s project directory.

    Uses ``claude_agent_sdk``'s UUID-remapping fork transform so the branched
    chat owns a completely independent transcript file (even when ``source_cwd``
    and ``target_cwd`` differ). Returns ``(forked_session_id, transcript_files)``.
    """
    from claude_agent_sdk import project_key_for_directory
    from claude_agent_sdk._internal.session_mutations import _build_fork_lines, _parse_fork_transcript

    src_path = Path(source_transcript_path) if source_transcript_path else None
    if src_path is None or not src_path.is_file():
        src_path = Path(config_dir) / "projects" / project_key_for_directory(source_cwd) / f"{source_session_id}.jsonl"
    if not src_path.is_file():
        raise FileNotFoundError(f"Claude source transcript not found: {src_path}")

    content = src_path.read_bytes()
    transcript, content_replacements = _parse_fork_transcript(content, source_session_id)
    forked_id, lines = _build_fork_lines(
        transcript,
        content_replacements,
        source_session_id,
        up_to_message_id,
        title,
        lambda: None,
    )

    if target_cwd != source_cwd:
        rewritten: list[str] = []
        for raw in lines:
            try:
                entry = json.loads(raw)
                if isinstance(entry, dict) and "cwd" in entry:
                    entry["cwd"] = target_cwd
                    rewritten.append(json.dumps(entry, separators=(",", ":")))
                    continue
            except (TypeError, ValueError):
                pass
            rewritten.append(raw)
        lines = rewritten

    target_dir = Path(config_dir) / "projects" / project_key_for_directory(target_cwd)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{forked_id}.jsonl"
    fd = os.open(str(target_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return forked_id, sessions.transcript_files(config_dir, target_cwd, forked_id)


# -- parallel ephemeral forked turns ---------------------------------------------------------


def _db(profile_id: str):
    from database_registry import get_database_registry
    return get_database_registry().get_database(profile_id)


def _check_plan_hold(kind: str, chat_id: int) -> None:
    from .scoped import TurnFailed, TurnResult
    from .small_calls import PlanCallError

    try:
        plan_pacing.check(kind)
    except PlanCallError as exc:
        raise TurnFailed(TurnResult(
            chat_id=chat_id, outcome="error",
            error=exc.error.message, error_code=exc.error.error_type,
        )) from None
    except Exception as exc:  # noqa: BLE001 - ChatGPT LLMUnavailableError hold
        code = getattr(exc, "code", None) or "plan_limit"
        raise TurnFailed(TurnResult(
            chat_id=chat_id, outcome="error",
            error=str(exc), error_code=str(code),
        )) from None


def _note_plan_error(kind: str, turn_error: Optional[errors.TurnError]) -> None:
    from .small_calls import PlanCallError

    if turn_error is not None and turn_error.error_type in ("plan_limit", "signed_out"):
        plan_pacing.note(kind, PlanCallError(turn_error))


def _format_context_block(kind, context: Optional[Any]) -> str:
    if context is None:
        return ""
    if isinstance(context, str):
        body = context.strip()
    elif isinstance(context, dict) and kind is not None and kind.context is not None:
        body = (kind.context(context) or "").strip()
    else:
        return ""
    return context_block.wrap(body, 1) if body else ""


def _compose_fork_prompt(text: str, *, ctx_block: str, seed_items: Optional[list] = None) -> str:
    parts: list[str] = []
    if seed_items:
        seeded = seeding.seed_text(seed_items)
        if seeded:
            parts.append(seeded)
    if ctx_block:
        parts.append(ctx_block)
    if text:
        parts.append(text)
    return "\n\n".join(parts)


async def _consume_ephemeral(session, *, timeout: float, driver_kind: str) -> tuple[str, Optional[errors.TurnError]]:
    """Read events from an ephemeral driver session until TurnEnded."""
    texts: list[str] = []
    fallback_result = ""
    turn_error: Optional[errors.TurnError] = None
    rate_limited: Optional[int] = None
    limit_hit = False

    async def read() -> None:
        nonlocal fallback_result, turn_error, rate_limited, limit_hit
        async for event in session.events():
            if isinstance(event, ev.Text):
                if event.text:
                    texts.append(event.text)
            elif isinstance(event, ev.ToolUse):
                # A tool call starts a new step; keep only text from the final answer step.
                texts.clear()
            elif isinstance(event, ev.RateLimit):
                if event.status == "rejected":
                    limit_hit = True
                    rate_limited = event.resets_at
            elif isinstance(event, ev.TurnEnded):
                if event.is_error:
                    turn_error = event.error or errors.from_turn(
                        event.result, event.api_error_status, event.subtype, rate_limited, limit_hit)
                elif event.result:
                    fallback_result = event.result
                return

    await asyncio.wait_for(read(), timeout=timeout)
    if turn_error is not None and driver_kind in ("claude", "antigravity"):
        _note_plan_error(driver_kind, turn_error)
    sep = "\n\n" if driver_kind == "antigravity" else ""
    last_text = sep.join(texts) if texts else fallback_result
    return last_text, turn_error


async def run_forked_turn(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    context: Optional[Any] = None,
    images: Optional[list[dict]] = None,
    caller_tools: Optional[list] = None,
    system_prompt: Optional[str] = None,
    max_steps: Optional[int] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    include_parent_history: bool = True,
    timeout: float = FORK_TIMEOUT_SECONDS,
):
    """Run an ephemeral, isolated single-turn fork off ``parent_chat_id``.

    Returns :class:`scoped.TurnResult` (with ``forked=True`` when the driver
    reused the parent's conversation context natively or via in-process
    snapshot). Raises :class:`scoped.TurnFailed` on error or timeout.
    Never writes to the parent chat's ``ChatItem`` or ``RuntimeSession`` rows.
    """
    from sqlalchemy import func

    from core.profile_context import ProfileScope
    from database import Chat, ChatItem, RuntimeInput

    from . import scoped
    from .actor import actors
    from .tool_calls import execution_workspace_dir, tool_scope

    with ProfileScope(profile_id):
        async with _db(profile_id).async_session_maker() as db_session:
            chat = await db_session.get(Chat, parent_chat_id)
            if chat is None or chat.deleted_at is not None:
                raise LookupError("no such chat")
            route = await chat_route(db_session, chat)
            if route is None:
                raise scoped.TurnFailed(scoped.TurnResult(
                    chat_id=parent_chat_id, outcome="error",
                    error="No model configured.", error_code="not_configured",
                ))
            kind = scoped.kind_of(chat)
            prompt = system_prompt if system_prompt is not None else await prompts.system_prompt(db_session, chat)
            workspace = str(execution_workspace_dir(chat))
            scope = tool_scope(chat)
            if include_parent_history:
                floor = scoped.history_floor(chat)
                upto = int(await db_session.scalar(select(func.coalesce(func.max(ChatItem.id), 0))
                                                   .where(ChatItem.chat_id == parent_chat_id)) or 0)
                exclude = set((await db_session.execute(select(RuntimeInput.source_item_id).where(
                    RuntimeInput.chat_id == parent_chat_id,
                    RuntimeInput.state.in_(("queued", "sent", "dropped")),
                    RuntimeInput.source_item_id.is_not(None),
                ))).scalars().all())
                all_history = await seeding.history(db_session, parent_chat_id)
                parent_revision = seeding.revision(all_history)
                prior_items = [i for i in all_history if i.id > floor and i.id <= upto and i.id not in exclude]
                claude_row = await sessions.current(db_session, parent_chat_id, driver="claude") if route.kind == "claude" else None
                acp_row = await sessions.current(db_session, parent_chat_id, driver="antigravity") if route.kind == "antigravity" else None
            else:
                floor = 0
                upto = 0
                exclude = set()
                parent_revision = ""
                prior_items = []
                claude_row = None
                acp_row = None

        eff_thinking = thinking if thinking is not None else (kind.thinking if kind is not None else True)
        eff_max_steps = max_steps if max_steps is not None else (kind.max_steps if kind is not None else None)
        agent_context = kind.correlation if kind is not None else "main"
        ctx_block = _format_context_block(kind, context)
        parent_actor = actors.existing(profile_id, parent_chat_id)
        parent_busy = bool(parent_actor is not None and parent_actor.running)
        included_user_ids = [i.id for i in prior_items if i.item_type == "user_message"]
        parent_turn_count = len(included_user_ids)
        parent_anchor_item_id = included_user_ids[-1] if included_user_ids else None

        if route.kind == "claude":
            _check_plan_hold("claude", parent_chat_id)
            return await _run_claude_fork(
                profile_id=profile_id, parent_chat_id=parent_chat_id, route=route,
                workspace=workspace, scope=scope, system_prompt=prompt,
                text=text, ctx_block=ctx_block, images=list(images or ()),
                caller_tools=list(caller_tools or ()), thinking=eff_thinking,
                max_turns=eff_max_steps,
                parent_row=claude_row, parent_revision=parent_revision,
                parent_busy=parent_busy, prior_items=prior_items,
                parent_turn_count=parent_turn_count,
                parent_anchor_item_id=parent_anchor_item_id,
                include_parent_history=include_parent_history, timeout=timeout,
            )

        if route.kind == "antigravity":
            _check_plan_hold("antigravity", parent_chat_id)
            return await _run_acp_fork(
                profile_id=profile_id, parent_chat_id=parent_chat_id, route=route,
                workspace=workspace, scope=scope, system_prompt=prompt,
                text=text, ctx_block=ctx_block, images=list(images or ()),
                caller_tools=list(caller_tools or ()), thinking=eff_thinking,
                parent_row=acp_row, parent_revision=parent_revision,
                parent_busy=parent_busy, prior_items=prior_items,
                parent_turn_count=parent_turn_count,
                parent_anchor_item_id=parent_anchor_item_id,
                include_parent_history=include_parent_history, timeout=timeout,
            )

        return await _run_pydantic_fork(
            profile_id=profile_id, parent_chat_id=parent_chat_id, route=route,
            workspace=workspace, scope=scope, system_prompt=prompt,
            agent_context=agent_context,
            text=text, ctx_block=ctx_block, images=list(images or ()),
            caller_tools=list(caller_tools or ()), floor=floor, upto=upto,
            exclude=exclude, prior_items=prior_items,
            parent_turn_count=parent_turn_count,
            parent_anchor_item_id=parent_anchor_item_id, thinking=eff_thinking,
            max_steps=eff_max_steps, max_tokens=max_tokens, temperature=temperature,
            include_parent_history=include_parent_history, timeout=timeout,
        )


async def _stream_ephemeral_events(
    harness,
    *,
    parent_chat_id: int,
    driver_kind: str,
    driver_name: str,
    model_name: Optional[str],
    meta_out: Optional[dict],
    on_session_id=None,
):
    from .scoped import TurnFailed, TurnResult

    saw_deltas = False
    yielded_any = False
    saw_turn_end = False
    rate_limited: Optional[int] = None
    limit_hit = False

    def _sync_sid(event_sid: Optional[str] = None) -> None:
        sid = getattr(harness, "session_id", None) or event_sid or None
        if sid:
            if meta_out is not None:
                meta_out["vendor_session_id"] = sid
            if on_session_id is not None:
                on_session_id(str(sid))

    async for event in harness.events():
        _sync_sid(getattr(event, "session_id", None))
        if isinstance(event, ev.TextDelta):
            if event.text:
                saw_deltas = True
                yielded_any = True
                yield event.text
        elif isinstance(event, ev.Text):
            if not saw_deltas and event.text:
                prefix = "\n\n" if (yielded_any and driver_kind == "antigravity") else ""
                yielded_any = True
                yield prefix + event.text
        elif isinstance(event, (ev.ThinkingDelta, ev.Reasoning)):
            yield ""
        elif isinstance(event, ev.RateLimit):
            if event.status == "rejected":
                limit_hit = True
                rate_limited = event.resets_at
        elif isinstance(event, ev.TurnEnded):
            saw_turn_end = True
            _sync_sid(getattr(event, "session_id", None))
            if meta_out is not None and isinstance(event.usage, dict):
                meta_out["usage"] = dict(event.usage)
            if event.is_error:
                turn_error = event.error or errors.from_turn(
                    event.result, event.api_error_status, event.subtype, rate_limited, limit_hit)
                if driver_kind in ("claude", "antigravity"):
                    _note_plan_error(driver_kind, turn_error)
                raise TurnFailed(TurnResult(
                    chat_id=parent_chat_id, outcome="error", text="",
                    error=turn_error.message, error_code=turn_error.error_type,
                    forked=False, driver=driver_name, model=model_name,
                    fork_mode="isolated_stream",
                    vendor_session_id=getattr(harness, "session_id", None) or None,
                ))
            if not yielded_any and event.result:
                yield event.result
            return

    if not saw_turn_end:
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", text="",
            error=f"{driver_kind.capitalize()} stream ended before TurnEnded.",
            error_code="stream_truncated",
            forked=False, driver=driver_name, model=model_name,
            fork_mode="isolated_stream",
            vendor_session_id=getattr(harness, "session_id", None) or None,
        ))


async def _stream_claude_fork(
    *,
    parent_chat_id: int,
    route,
    workspace: str,
    system_prompt: str,
    text: str,
    thinking: Optional[bool],
    meta_out: Optional[dict],
):
    from ai_connections.claude import provider as claude
    from config import get_settings

    from .drivers.acp import _await_uninterruptible
    from .drivers.claude import ClaudeSession, ToolsNotConnected
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "claude"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    located = await claude.locate()
    if located is None:
        err = errors.not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="isolated_stream",
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))

    spec = ev.SessionSpec(
        program=str(located.path),
        declared_env=declared,
        cwd=workspace,
        system_prompt=system_prompt,
        mcp_url="",
        mcp_token="",
        tool_names=[],
        model=route.model_id,
        effort=route.effort,
        thinking=thinking,
        persist=False,
        max_turns=1,
        stream_deltas=True,
    )
    harness = ClaudeSession(spec)
    try:
        await harness.start()
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=text, images=[], opens_turn=True,
        ))
        async for delta in _stream_ephemeral_events(
            harness,
            parent_chat_id=parent_chat_id,
            driver_kind="claude",
            driver_name=driver_name,
            model_name=model_name,
            meta_out=meta_out,
        ):
            yield delta
    except ToolsNotConnected as exc:
        err = errors.tools_not_connected(str(exc))
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            forked=False, driver=driver_name, model=model_name, fork_mode="isolated_stream",
            vendor_session_id=getattr(harness, "session_id", None) or None,
        )) from None
    except (TurnFailed, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001 - wrap SDK/process failures as TurnFailed
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Claude stopped unexpectedly: {exc}", error_code="harness_error",
            forked=False, driver=driver_name, model=model_name, fork_mode="isolated_stream",
            vendor_session_id=getattr(harness, "session_id", None) or None,
        )) from None
    finally:
        await _await_uninterruptible(harness.close())


async def _stream_acp_fork(
    *,
    parent_chat_id: int,
    route,
    workspace: str,
    system_prompt: str,
    text: str,
    thinking: Optional[bool],
    meta_out: Optional[dict],
):
    from ai_connections.antigravity import provider as agy
    from config import get_settings

    from .drivers.acp import (
        GEMINI_MODEL,
        AcpSession,
        NotReady,
        _await_uninterruptible,
        chat_store,
        session_identity,
        not_gemini,
        not_installed,
    )
    from .drivers.claude import SessionLost
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "antigravity"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    if not GEMINI_MODEL.fullmatch(route.model_id or ""):
        err = not_gemini(route.model_id)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="isolated_stream",
        ))
    located = await agy.locate()
    if located is None:
        err = not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="isolated_stream",
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    store = chat_store()
    account = session_identity(agy, located, declared)

    spec = ev.SessionSpec(
        program=str(located.path),
        declared_env=declared,
        cwd=workspace,
        system_prompt=system_prompt,
        mcp_url="",
        mcp_token="",
        tool_names=[],
        model=route.model_id,
        effort=route.effort,
        thinking=thinking,
        persist=False,
        stream_deltas=True,
    )
    harness = AcpSession(spec, sign_in_guard=True, store=store)
    harness.account = account
    try:
        await harness.start()
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=text, images=[], opens_turn=True,
        ))
        async for delta in _stream_ephemeral_events(
            harness,
            parent_chat_id=parent_chat_id,
            driver_kind="antigravity",
            driver_name=driver_name,
            model_name=model_name,
            meta_out=meta_out,
        ):
            yield delta
    except TurnFailed:
        raise
    except NotReady as exc:
        _note_plan_error("antigravity", exc.error)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=exc.error.message, error_code=exc.error.error_type,
            forked=False, driver=driver_name, model=model_name, fork_mode="isolated_stream",
            vendor_session_id=getattr(harness, "session_id", None) or None,
        )) from None
    except (SessionLost, OSError) as exc:
        err = getattr(exc, "error", None)
        if err is not None:
            _note_plan_error("antigravity", err)
            raise TurnFailed(TurnResult(
                chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
                forked=False, driver=driver_name, model=model_name, fork_mode="isolated_stream",
                vendor_session_id=getattr(harness, "session_id", None) or None,
            )) from None
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Antigravity stopped unexpectedly: {exc}", error_code="harness_error",
            forked=False, driver=driver_name, model=model_name, fork_mode="isolated_stream",
            vendor_session_id=getattr(harness, "session_id", None) or None,
        )) from None
    finally:
        await _await_uninterruptible(harness.close())


async def stream_forked_turn(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    system_prompt: Optional[str] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    meta_out: Optional[dict] = None,
):
    """Stream text deltas for an isolated, tool-free single-turn fork off ``parent_chat_id``.

    Streams deltas for OpenAI-compatible ``pydantic_ai`` endpoints, the Responses API (an
    OpenAI key or the ChatGPT plan), Claude (via ``include_partial_messages``), and
    Antigravity (via ACP ``agent_message_chunk``). Raises ``llm_http.StreamUnsupported``
    before yielding any delta when the chat's provider does not support streaming here
    (Anthropic API), so callers can fall back to ``run_forked_turn``.
    """
    import contextlib

    from core.profile_context import ProfileScope
    from database import Chat
    from llm import llm_stream_text
    from llm_correlation import llm_correlation_context
    from llm_http import StreamUnsupported
    from llm_resolver import ephemeral_plan_pacing, get_chat_llm_config, get_effective_llm_config

    from . import scoped
    from .tool_calls import execution_workspace_dir

    with ProfileScope(profile_id):
        async with _db(profile_id).async_session_maker() as db_session:
            chat = await db_session.get(Chat, parent_chat_id)
            if chat is None or chat.deleted_at is not None:
                raise LookupError("no such chat")
            route = await chat_route(db_session, chat)
            if route is None:
                raise scoped.TurnFailed(scoped.TurnResult(
                    chat_id=parent_chat_id, outcome="error",
                    error="No model configured.", error_code="not_configured",
                ))
            kind = scoped.kind_of(chat)
            prompt = system_prompt if system_prompt is not None else await prompts.system_prompt(db_session, chat)
            workspace = str(execution_workspace_dir(chat)) if route.kind in ("claude", "antigravity") else ""

        eff_thinking = thinking if thinking is not None else (kind.thinking if kind is not None else False)
        agent_context = kind.correlation if kind is not None else "main"
        driver_name = getattr(route, "kind", None) or "pydantic_ai"
        model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)
        if meta_out is not None:
            meta_out.update({
                "driver": driver_name,
                "model": model_name,
                "forked": False,
                "fork_mode": "isolated_stream",
                "fork_reason": None,
                "parent_turn_count": 0,
                "parent_anchor_item_id": None,
            })

        if route.kind == "claude":
            _check_plan_hold("claude", parent_chat_id)
            async with contextlib.aclosing(
                _stream_claude_fork(
                    parent_chat_id=parent_chat_id, route=route, workspace=workspace,
                    system_prompt=prompt, text=text, thinking=eff_thinking, meta_out=meta_out,
                )
            ) as stream:
                async for delta in stream:
                    yield delta
            return

        if route.kind == "antigravity":
            _check_plan_hold("antigravity", parent_chat_id)
            async with contextlib.aclosing(
                _stream_acp_fork(
                    parent_chat_id=parent_chat_id, route=route, workspace=workspace,
                    system_prompt=prompt, text=text, thinking=eff_thinking, meta_out=meta_out,
                )
            ) as stream:
                async for delta in stream:
                    yield delta
            return

        with ephemeral_plan_pacing():
            if route.role == "agent":
                config = await get_chat_llm_config(route.model_slug, role="agent", effort=route.effort)
            else:
                config = await get_effective_llm_config(route.role, route.project_id)
            if getattr(config, "provider_kind", None) == "anthropic":
                raise StreamUnsupported("anthropic")
            messages: list[dict] = []
            if prompt:
                messages.append({"role": "system", "content": prompt})
            messages.append({"role": "user", "content": text})
            eff_max = max_tokens if (isinstance(max_tokens, int) and max_tokens > 0) else 1500
            eff_temp = float(temperature) if isinstance(temperature, (int, float)) else 0.3
            with llm_correlation_context(agent_context, chat_id=parent_chat_id):
                async with contextlib.aclosing(
                    llm_stream_text(
                        config,
                        messages,
                        max_tokens=eff_max,
                        temperature=eff_temp,
                        enable_thinking=bool(eff_thinking),
                        cacheable=True,
                        session_id=f"chat-{parent_chat_id}",
                    )
                ) as stream:
                    async for delta in stream:
                        yield delta


def _finish_fork_result(
    chat_id: int,
    last_text: str,
    turn_error: Optional[errors.TurnError],
    tool_calls: list,
    *,
    forked: bool,
    driver: Optional[str] = None,
    model: Optional[str] = None,
    fork_mode: Optional[str] = None,
    fork_reason: Optional[str] = None,
    parent_turn_count: Optional[int] = None,
    parent_anchor_item_id: Optional[int] = None,
    vendor_session_id: Optional[str] = None,
):
    from .scoped import TurnFailed, TurnResult

    if turn_error is not None:
        raise TurnFailed(TurnResult(
            chat_id=chat_id, outcome="error", text=last_text, tool_calls=tool_calls,
            error=turn_error.message, error_code=turn_error.error_type, forked=forked,
            driver=driver, model=model, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=vendor_session_id,
        ))
    refused = False
    if not tool_calls and last_text:
        from refusal_detection import is_refusal
        refused = bool(is_refusal(last_text))
    return TurnResult(
        chat_id=chat_id, outcome="completed", text=last_text,
        tool_calls=tool_calls, refused=refused, forked=forked,
        driver=driver, model=model, fork_mode=fork_mode, fork_reason=fork_reason,
        parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
        vendor_session_id=vendor_session_id,
    )


async def _run_pydantic_fork(
    *,
    profile_id: str,
    parent_chat_id: int,
    route,
    workspace: str,
    scope: str,
    system_prompt: str,
    agent_context: str,
    text: str,
    ctx_block: str,
    images: list[dict],
    caller_tools: list,
    floor: int,
    upto: int,
    exclude: set[int],
    prior_items: list,
    parent_turn_count: int = 0,
    parent_anchor_item_id: Optional[int] = None,
    thinking: bool,
    max_steps: Optional[int],
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    include_parent_history: bool = True,
    timeout: float,
):
    from .drivers.pydantic_ai import MAX_STEPS, PydanticSession
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "pydantic_ai"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)
    if not include_parent_history:
        fork_mode = "isolated"
        fork_reason = None
        forked = False
    else:
        fork_mode = "prefix_snapshot" if prior_items else "fresh"
        fork_reason = None if prior_items else "no_parent_history"
        forked = bool(prior_items)

    _token, grant = grants.issue_fork(
        profile_id=profile_id, chat_id=parent_chat_id, workspace_dir=workspace,
        tool_scope=scope, model_slug=route.model_slug,
    )
    hosts.attach_grant_tools(grant.grant_id, caller_tools)
    session = PydanticSession(
        profile_id=profile_id, chat_id=parent_chat_id, grant=grant,
        route=route, tool_scope=scope,
    )
    session.ephemeral = True
    session.scoped = True
    session.thinking = thinking
    session.max_steps = max_steps or MAX_STEPS
    session.tools_enabled = bool(caller_tools)
    session.begin_turn(
        system_prompt=system_prompt, agent_context=agent_context,
        floor=floor, upto=upto, exclude=exclude,
        include_history=include_parent_history,
        max_tokens=max_tokens, temperature=temperature,
    )
    prompt_text = _compose_fork_prompt(text, ctx_block=ctx_block)
    try:
        await session.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=prompt_text,
            images=images, opens_turn=True,
        ))
        last_text, turn_error = await _consume_ephemeral(session, timeout=timeout, driver_kind=route.kind)
        tool_calls = hosts.grant_tool_calls(grant.grant_id)
    except asyncio.TimeoutError:
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error="The forked turn timed out.", error_code="timeout",
            tool_calls=hosts.grant_tool_calls(grant.grant_id),
            forked=forked,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
        )) from None
    finally:
        try:
            await asyncio.shield(session.close())
        finally:
            hosts.forget_grant(grant.grant_id)
            grants.revoke_grant(grant.grant_id)
    return _finish_fork_result(
        parent_chat_id, last_text, turn_error, tool_calls,
        forked=forked, driver=driver_name, model=model_name,
        fork_mode=fork_mode, fork_reason=fork_reason, parent_turn_count=parent_turn_count,
        parent_anchor_item_id=parent_anchor_item_id,
    )


async def _run_claude_fork(
    *,
    profile_id: str,
    parent_chat_id: int,
    route,
    workspace: str,
    scope: str,
    system_prompt: str,
    text: str,
    ctx_block: str,
    images: list[dict],
    caller_tools: list,
    thinking: Optional[bool] = None,
    max_turns: Optional[int],
    parent_row,
    parent_revision: str,
    parent_busy: bool,
    prior_items: list,
    parent_turn_count: int = 0,
    parent_anchor_item_id: Optional[int] = None,
    include_parent_history: bool = True,
    timeout: float,
):
    from ai_connections import claude_launch
    from ai_connections.claude import provider as claude
    from config import get_settings
    from core.listener import port

    from .actor import _sign_in
    from .drivers.claude import ClaudeSession, SessionLost, ToolsNotConnected
    from .mcp.endpoint import endpoint
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "claude"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    located = await claude.locate()
    if located is None:
        err = errors.not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, parent_turn_count=parent_turn_count,
            parent_anchor_item_id=parent_anchor_item_id,
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    config = sessions.config_dir(claude_launch.environment(declared))
    account = _sign_in(claude, located, declared)
    bind = sessions.binding(profile_id, route.provider_id, f"{config}|{account or 'unknown-' + uuid.uuid4().hex}")

    fallback_reason: Optional[str] = None
    if not include_parent_history:
        can_fork = False
    else:
        if parent_busy:
            fallback_reason = "parent_busy"
        elif parent_row is None:
            fallback_reason = "no_parent_session"
        else:
            stale_reason = sessions.needs_fresh(parent_row, bind=bind, revision=parent_revision)
            if stale_reason is not None:
                fallback_reason = f"stale:{stale_reason}"
            elif not Path(sessions.transcript_files(config, workspace, parent_row.vendor_session_id)[0]).is_file():
                fallback_reason = "missing_transcript"
        can_fork = fallback_reason is None

    token, grant = grants.issue_fork(
        profile_id=profile_id, chat_id=parent_chat_id, workspace_dir=workspace,
        tool_scope=scope, model_slug=route.model_slug,
    )
    hosts.attach_grant_tools(grant.grant_id, caller_tools)
    mcp_url = f"http://127.0.0.1:{port()}/agent-mcp/" if caller_tools else ""
    mcp_token = token if caller_tools else ""
    tool_names = [t.name for t in caller_tools]

    def build_spec(*, native_fork: bool) -> ev.SessionSpec:
        return ev.SessionSpec(
            program=str(located.path),
            declared_env=declared,
            cwd=workspace,
            system_prompt=system_prompt,
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            tool_names=tool_names,
            model=route.model_id,
            effort=route.effort,
            thinking=thinking,
            resume=parent_row.vendor_session_id if native_fork and parent_row is not None else None,
            fork=native_fork,
            persist=False,
            max_turns=max_turns,
        )

    def _fork_meta(used_native: bool) -> tuple[str, Optional[str]]:
        if not include_parent_history:
            return "isolated", None
        if used_native:
            return "native_fork", None
        if prior_items:
            return "seeded_fallback", fallback_reason or "seeded_fallback"
        return "fresh", "no_parent_history"

    harness: Optional[ClaudeSession] = None
    used_native_fork = False

    def _fork_vendor_session_id() -> Optional[str]:
        sid = getattr(harness, "session_id", None) if harness is not None else None
        if not sid:
            return None
        if used_native_fork and parent_row is not None and sid == parent_row.vendor_session_id:
            return None
        return sid

    try:
        if can_fork:
            attempt = ClaudeSession(build_spec(native_fork=True))
            try:
                await attempt.start()
                harness = attempt
                used_native_fork = True
            except (asyncio.CancelledError, ToolsNotConnected):
                await asyncio.shield(attempt.close())
                raise
            except Exception as exc:  # noqa: BLE001 - SDK connection/process errors fall back to seeded session
                fallback_reason = f"native_fork_failed:{type(exc).__name__}"
                log.info("ephemeral claude fork couldn't start; falling back to seeded session",
                         chat=parent_chat_id, error=type(exc).__name__)
                await asyncio.shield(attempt.close())
        if harness is None:
            harness = ClaudeSession(build_spec(native_fork=False))
            await harness.start()

        if mcp_url and not {"initialize", "tools/list"} <= endpoint.attached(grant.grant_id):
            raise ToolsNotConnected("the forked session never listed Stimma's tools")

        prompt_text = _compose_fork_prompt(
            text, ctx_block=ctx_block,
            seed_items=None if used_native_fork else prior_items,
        )
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=prompt_text,
            images=images, opens_turn=True,
        ))
        last_text, turn_error = await _consume_ephemeral(harness, timeout=timeout, driver_kind="claude")
        tool_calls = hosts.grant_tool_calls(grant.grant_id)
    except asyncio.TimeoutError:
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error="The forked turn timed out.", error_code="timeout",
            tool_calls=hosts.grant_tool_calls(grant.grant_id),
            forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    except ToolsNotConnected as exc:
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        err = errors.tools_not_connected(str(exc))
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    except (TurnFailed, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001 - wrap SDK/process failures as TurnFailed
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Claude stopped unexpectedly: {exc}", error_code="harness_error",
            tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    finally:
        fork_vendor_sid = _fork_vendor_session_id()
        try:
            if harness is not None:
                await asyncio.shield(harness.close())
        finally:
            hosts.forget_grant(grant.grant_id)
            grants.revoke_grant(grant.grant_id)

    fork_mode, fork_reason = _fork_meta(used_native_fork)
    return _finish_fork_result(
        parent_chat_id, last_text, turn_error, tool_calls,
        forked=used_native_fork, driver=driver_name, model=model_name,
        fork_mode=fork_mode, fork_reason=fork_reason, parent_turn_count=parent_turn_count,
        parent_anchor_item_id=parent_anchor_item_id, vendor_session_id=fork_vendor_sid,
    )


async def _run_acp_fork(
    *,
    profile_id: str,
    parent_chat_id: int,
    route,
    workspace: str,
    scope: str,
    system_prompt: str,
    text: str,
    ctx_block: str,
    images: list[dict],
    caller_tools: list,
    thinking: Optional[bool] = None,
    parent_row,
    parent_revision: str,
    parent_busy: bool,
    prior_items: list,
    parent_turn_count: int = 0,
    parent_anchor_item_id: Optional[int] = None,
    include_parent_history: bool = True,
    timeout: float,
):
    from ai_connections.antigravity import provider as agy
    from config import get_settings
    from core.listener import port

    from .drivers.acp import (
        GEMINI_MODEL,
        AcpSession,
        NotReady,
        Store,
        _await_uninterruptible,
        _tools_attached,
        chat_store,
        session_identity,
        not_gemini,
        not_installed,
    )
    from .drivers.claude import SessionLost
    from .mcp.endpoint import endpoint
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "antigravity"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    if not GEMINI_MODEL.fullmatch(route.model_id or ""):
        err = not_gemini(route.model_id)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, parent_turn_count=parent_turn_count,
            parent_anchor_item_id=parent_anchor_item_id,
        ))
    located = await agy.locate()
    if located is None:
        err = not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, parent_turn_count=parent_turn_count,
            parent_anchor_item_id=parent_anchor_item_id,
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    store = chat_store()
    account = session_identity(agy, located, declared)
    bind = sessions.binding(profile_id, route.provider_id,
                            f"{store.key()}|{account or 'unknown-' + uuid.uuid4().hex}")

    same_store = False
    if parent_row is not None:
        src_store = Store.from_json(parent_row.transcript_files)
        same_store = src_store is not None and src_store.key() == store.key()

    fallback_reason: Optional[str] = None
    if not include_parent_history:
        can_fork = False
    else:
        if parent_busy:
            fallback_reason = "parent_busy"
        elif parent_row is None:
            fallback_reason = "no_parent_session"
        elif not same_store:
            fallback_reason = "different_store"
        else:
            stale_reason = sessions.needs_fresh(parent_row, bind=bind, revision=parent_revision)
            if stale_reason is not None:
                fallback_reason = f"stale:{stale_reason}"
        can_fork = fallback_reason is None

    def _fork_meta(used_native: bool) -> tuple[str, Optional[str]]:
        if not include_parent_history:
            return "isolated", None
        if used_native:
            return "native_fork", None
        if prior_items:
            return "seeded_fallback", fallback_reason or "seeded_fallback"
        return "fresh", "no_parent_history"

    token, grant = grants.issue_fork(
        profile_id=profile_id, chat_id=parent_chat_id, workspace_dir=workspace,
        tool_scope=scope, model_slug=route.model_slug,
    )
    hosts.attach_grant_tools(grant.grant_id, caller_tools)
    mcp_url = f"http://127.0.0.1:{port()}/agent-mcp/" if caller_tools else ""
    mcp_token = token if caller_tools else ""
    tool_names = [t.name for t in caller_tools]

    spec = ev.SessionSpec(
        program=str(located.path),
        declared_env=declared,
        cwd=workspace,
        system_prompt=system_prompt,
        mcp_url=mcp_url,
        mcp_token=mcp_token,
        tool_names=tool_names,
        model=route.model_id,
        effort=route.effort,
        thinking=thinking,
        resume=parent_row.vendor_session_id if can_fork and parent_row is not None else None,
        fork=can_fork,
        persist=False,
    )
    harness = AcpSession(spec, sign_in_guard=True, store=store, profile_id=profile_id)
    harness.account = account
    used_native_fork = False

    def _fork_vendor_session_id() -> Optional[str]:
        sid = getattr(harness, "session_id", None) or None
        if not sid:
            return None
        if parent_row is not None and sid == parent_row.vendor_session_id:
            return None
        return sid

    try:
        await harness.start()
        used_native_fork = bool(harness.forked)
        if can_fork and not used_native_fork:
            fallback_reason = "acp_fork_unsupported"
        if mcp_url and not await _tools_attached(endpoint, grant.grant_id):
            fork_mode, fork_reason = _fork_meta(used_native_fork)
            err = errors.tools_not_connected("agy never listed Stimma's tools")
            raise TurnFailed(TurnResult(
                chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
                forked=used_native_fork,
                driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
                parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
                vendor_session_id=_fork_vendor_session_id(),
            ))

        prompt_text = _compose_fork_prompt(
            text, ctx_block=ctx_block,
            seed_items=None if used_native_fork else prior_items,
        )
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=prompt_text,
            images=images, opens_turn=True,
        ))
        last_text, turn_error = await _consume_ephemeral(harness, timeout=timeout, driver_kind="antigravity")
        tool_calls = hosts.grant_tool_calls(grant.grant_id)
    except TurnFailed:
        raise
    except NotReady as exc:
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        _note_plan_error("antigravity", exc.error)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=exc.error.message, error_code=exc.error.error_type,
            tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    except asyncio.TimeoutError:
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error="The forked turn timed out.", error_code="timeout",
            tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    except (SessionLost, OSError) as exc:
        fork_mode, fork_reason = _fork_meta(used_native_fork)
        err = getattr(exc, "error", None)
        if err is not None:
            _note_plan_error("antigravity", err)
            raise TurnFailed(TurnResult(
                chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
                tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
                driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
                parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
                vendor_session_id=_fork_vendor_session_id(),
            )) from None
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Antigravity stopped unexpectedly: {exc}", error_code="harness_error",
            tool_calls=hosts.grant_tool_calls(grant.grant_id), forked=used_native_fork,
            driver=driver_name, model=model_name, fork_mode=fork_mode, fork_reason=fork_reason,
            parent_turn_count=parent_turn_count, parent_anchor_item_id=parent_anchor_item_id,
            vendor_session_id=_fork_vendor_session_id(),
        )) from None
    finally:
        fork_vendor_sid = _fork_vendor_session_id()
        try:
            await _await_uninterruptible(harness.close())
        finally:
            hosts.forget_grant(grant.grant_id)
            grants.revoke_grant(grant.grant_id)

    fork_mode, fork_reason = _fork_meta(used_native_fork)
    return _finish_fork_result(
        parent_chat_id, last_text, turn_error, tool_calls,
        forked=used_native_fork, driver=driver_name, model=model_name,
        fork_mode=fork_mode, fork_reason=fork_reason, parent_turn_count=parent_turn_count,
        parent_anchor_item_id=parent_anchor_item_id, vendor_session_id=fork_vendor_sid,
    )


async def _stream_claude_persistent_fork(
    *,
    profile_id: str,
    parent_chat_id: int,
    route,
    workspace: str,
    system_prompt: str,
    text: str,
    thinking: Optional[bool],
    parent_row,
    parent_revision: str,
    parent_busy: bool,
    prior_items: list,
    parent_turn_count: int,
    parent_anchor_item_id: Optional[int],
    resume_fork_id: Optional[str],
    fork_state: Optional[dict],
    meta_out: Optional[dict],
):
    from ai_connections import claude_launch
    from ai_connections.claude import provider as claude
    from config import get_settings

    from .actor import _sign_in
    from .drivers.acp import _await_uninterruptible
    from .drivers.claude import ClaudeSession, ToolsNotConnected
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "claude"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    located = await claude.locate()
    if located is None:
        err = errors.not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="native_fork",
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    config_dir = sessions.config_dir(claude_launch.environment(declared))
    account = _sign_in(claude, located, declared)
    bind = sessions.binding(profile_id, route.provider_id, f"{config_dir}|{account or 'unknown-' + uuid.uuid4().hex}")

    fallback_reason: Optional[str] = None
    can_native_fork = False
    if not resume_fork_id:
        if parent_busy:
            fallback_reason = "parent_busy"
        elif parent_row is None:
            fallback_reason = "no_parent_session"
        else:
            stale_reason = sessions.needs_fresh(parent_row, bind=bind, revision=parent_revision)
            if stale_reason is not None:
                fallback_reason = f"stale:{stale_reason}"
            elif not Path(sessions.transcript_files(config_dir, workspace, parent_row.vendor_session_id)[0]).is_file():
                fallback_reason = "missing_transcript"
        can_native_fork = fallback_reason is None

    def _build_spec(*, resume_sid: Optional[str], do_fork: bool) -> ev.SessionSpec:
        return ev.SessionSpec(
            program=str(located.path),
            declared_env=declared,
            cwd=workspace,
            system_prompt=system_prompt,
            mcp_url="",
            mcp_token="",
            tool_names=[],
            model=route.model_id,
            effort=route.effort,
            thinking=thinking,
            resume=resume_sid,
            fork=do_fork,
            persist=True,
            max_turns=1,
            stream_deltas=True,
        )

    harness: Optional[ClaudeSession] = None
    mode = "fresh"
    forked = False
    parent_sid = parent_row.vendor_session_id if parent_row is not None else None
    observed_child_sid: Optional[str] = None
    completed = False

    def _cleanup_meta_for(child_sid: str) -> dict:
        return {
            "driver": "claude",
            "vendor_session_id": child_sid,
            "parent_session_id": parent_sid,
            "cwd": workspace,
            "config_dir": str(config_dir),
        }

    def _track_child_sid(sid: Optional[str]) -> None:
        nonlocal observed_child_sid
        if sid and sid != parent_sid:
            observed_child_sid = str(sid)
            if meta_out is not None:
                meta_out["vendor_session_id"] = observed_child_sid

    try:
        if resume_fork_id:
            attempt = ClaudeSession(_build_spec(resume_sid=resume_fork_id, do_fork=False))
            try:
                await attempt.start()
                harness = attempt
                mode = "fork_resume"
                forked = True
                _track_child_sid(getattr(harness, "session_id", None))
            except (asyncio.CancelledError, ToolsNotConnected):
                await _await_uninterruptible(attempt.close())
                raise
            except Exception as exc:  # noqa: BLE001 - fall back to fresh fork off parent
                fallback_reason = f"fork_resume_failed:{type(exc).__name__}"
                log.info("persistent claude fork resume failed; re-forking from parent",
                         chat=parent_chat_id, error=type(exc).__name__)
                await _await_uninterruptible(attempt.close())
                if parent_row is not None and not parent_busy:
                    stale_reason = sessions.needs_fresh(parent_row, bind=bind, revision=parent_revision)
                    can_native_fork = stale_reason is None

        if harness is None and can_native_fork and parent_row is not None:
            attempt = ClaudeSession(_build_spec(resume_sid=parent_row.vendor_session_id, do_fork=True))
            try:
                await attempt.start()
                harness = attempt
                mode = "native_fork"
                forked = True
                _track_child_sid(getattr(harness, "session_id", None))
            except (asyncio.CancelledError, ToolsNotConnected):
                await _await_uninterruptible(attempt.close())
                raise
            except Exception as exc:  # noqa: BLE001 - fall back to seeded persistent session
                fallback_reason = f"native_fork_failed:{type(exc).__name__}"
                log.info("persistent claude fork couldn't start; falling back to seeded session",
                         chat=parent_chat_id, error=type(exc).__name__)
                await _await_uninterruptible(attempt.close())

        if harness is None:
            harness = ClaudeSession(_build_spec(resume_sid=None, do_fork=False))
            await harness.start()
            mode = "seeded_fallback" if prior_items else "fresh"
            forked = False
            _track_child_sid(getattr(harness, "session_id", None))

        if meta_out is not None:
            meta_out.update({
                "driver": driver_name,
                "model": model_name,
                "forked": forked,
                "fork_mode": mode,
                "fork_reason": None if forked else (fallback_reason or ("no_parent_history" if not prior_items else None)),
                "parent_turn_count": parent_turn_count,
                "parent_anchor_item_id": parent_anchor_item_id,
            })

        prompt_text = text if forked else _compose_fork_prompt(text, seed_items=prior_items, ctx_block=None)
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=prompt_text, images=[], opens_turn=True,
        ))
        async for delta in _stream_ephemeral_events(
            harness,
            parent_chat_id=parent_chat_id,
            driver_kind="claude",
            driver_name=driver_name,
            model_name=model_name,
            meta_out=meta_out,
            on_session_id=_track_child_sid,
        ):
            yield delta

        _track_child_sid(getattr(harness, "session_id", None))
        completed = True
        if observed_child_sid:
            if fork_state is not None:
                fork_state["driver"] = "claude"
                fork_state["vendor_session_id"] = observed_child_sid
                fork_state["cleanup_meta"] = _cleanup_meta_for(observed_child_sid)
    except ToolsNotConnected as exc:
        err = errors.tools_not_connected(str(exc))
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            forked=forked, driver=driver_name, model=model_name, fork_mode=mode,
            vendor_session_id=observed_child_sid or (getattr(harness, "session_id", None) if harness else None),
        )) from None
    except (TurnFailed, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Claude stopped unexpectedly: {exc}", error_code="harness_error",
            forked=forked, driver=driver_name, model=model_name, fork_mode=mode,
            vendor_session_id=observed_child_sid or (getattr(harness, "session_id", None) if harness else None),
        )) from None
    finally:
        if harness is not None:
            _track_child_sid(getattr(harness, "session_id", None))
            await _await_uninterruptible(harness.close())
            _track_child_sid(getattr(harness, "session_id", None))
        if not completed and observed_child_sid and observed_child_sid != parent_sid:
            if observed_child_sid != resume_fork_id:
                await _await_uninterruptible(cleanup_persistent_fork(_cleanup_meta_for(observed_child_sid)))
            elif fork_state is not None and not fork_state.get("cleanup_meta"):
                fork_state["cleanup_meta"] = _cleanup_meta_for(observed_child_sid)


async def _stream_acp_persistent_fork(
    *,
    profile_id: str,
    parent_chat_id: int,
    route,
    workspace: str,
    system_prompt: str,
    text: str,
    thinking: Optional[bool],
    parent_row,
    parent_revision: str,
    parent_busy: bool,
    prior_items: list,
    parent_turn_count: int,
    parent_anchor_item_id: Optional[int],
    resume_fork_id: Optional[str],
    fork_state: Optional[dict],
    meta_out: Optional[dict],
):
    from ai_connections.antigravity import provider as agy
    from config import get_settings

    from .drivers.acp import (
        GEMINI_MODEL,
        AcpSession,
        NotReady,
        Store,
        _await_uninterruptible,
        chat_store,
        session_identity,
        not_gemini,
        not_installed,
    )
    from .drivers.claude import SessionLost
    from .scoped import TurnFailed, TurnResult

    driver_name = getattr(route, "kind", None) or "antigravity"
    model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)

    if not GEMINI_MODEL.fullmatch(route.model_id or ""):
        err = not_gemini(route.model_id)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="native_fork",
        ))
    located = await agy.locate()
    if located is None:
        err = not_installed()
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
            driver=driver_name, model=model_name, fork_mode="native_fork",
        ))

    provider = next((p for p in get_settings().llm_providers if p.id == route.provider_id), None)
    declared = agy.chat_env(located, dict(getattr(provider, "env", {}) or {}))
    store = chat_store()
    account = session_identity(agy, located, declared)
    bind = sessions.binding(profile_id, route.provider_id,
                            f"{store.key()}|{account or 'unknown-' + uuid.uuid4().hex}")

    same_store = False
    if parent_row is not None:
        src_store = Store.from_json(parent_row.transcript_files)
        same_store = src_store is not None and src_store.key() == store.key()

    fallback_reason: Optional[str] = None
    can_native_fork = False
    if resume_fork_id and _AGY_FORK_IDENTITY.get(resume_fork_id, account) != account:
        # Made under another sign-in or key: never resumed under this one; forked or seeded afresh.
        log.info("agy fork session made under another identity; not resumed")
        resume_fork_id = None
    if not resume_fork_id:
        if parent_busy:
            fallback_reason = "parent_busy"
        elif parent_row is None:
            fallback_reason = "no_parent_session"
        elif not same_store:
            fallback_reason = "different_store"
        else:
            stale_reason = sessions.needs_fresh(parent_row, bind=bind, revision=parent_revision)
            if stale_reason is not None:
                fallback_reason = f"stale:{stale_reason}"
        can_native_fork = fallback_reason is None

    def _build_spec(*, resume_sid: Optional[str], do_fork: bool) -> ev.SessionSpec:
        return ev.SessionSpec(
            program=str(located.path),
            declared_env=declared,
            cwd=workspace,
            system_prompt=system_prompt,
            mcp_url="",
            mcp_token="",
            tool_names=[],
            model=route.model_id,
            effort=route.effort,
            thinking=thinking,
            resume=resume_sid,
            fork=do_fork,
            persist=True,
            stream_deltas=True,
        )

    harness: Optional[AcpSession] = None
    mode = "fresh"
    forked = False
    parent_sid = parent_row.vendor_session_id if parent_row is not None else None
    observed_child_sid: Optional[str] = None
    completed = False

    def _cleanup_meta_for(child_sid: str) -> dict:
        return {
            "driver": "antigravity",
            "vendor_session_id": child_sid,
            "parent_session_id": parent_sid,
            "program": str(located.path),
            "store": store,
            "declared_env": dict(declared),
            "cwd": workspace,
        }

    def _track_child_sid(sid: Optional[str]) -> None:
        nonlocal observed_child_sid
        if sid and sid != parent_sid:
            observed_child_sid = str(sid)
            _AGY_FORK_IDENTITY[observed_child_sid] = account
            if meta_out is not None:
                meta_out["vendor_session_id"] = observed_child_sid

    try:
        if resume_fork_id:
            attempt = AcpSession(_build_spec(resume_sid=resume_fork_id, do_fork=False), sign_in_guard=True, store=store,
                                 profile_id=profile_id)
            attempt.account = account
            try:
                await attempt.start()
                attempt_sid = getattr(attempt, "session_id", None) or None
                if attempt_sid == resume_fork_id:
                    harness = attempt
                    mode = "fork_resume"
                    forked = True
                    _track_child_sid(attempt_sid)
                else:
                    # ACP started a fresh session instead of resuming; close and clean up the orphan.
                    await _await_uninterruptible(attempt.close())
                    if attempt_sid and attempt_sid != parent_sid:
                        await _await_uninterruptible(cleanup_persistent_fork(_cleanup_meta_for(attempt_sid)))
                    fallback_reason = "fork_resume_lost"
            except (asyncio.CancelledError, NotReady):
                attempt_sid = getattr(attempt, "session_id", None) or None
                await _await_uninterruptible(attempt.close())
                if attempt_sid and attempt_sid != parent_sid and attempt_sid != resume_fork_id:
                    await _await_uninterruptible(cleanup_persistent_fork(_cleanup_meta_for(attempt_sid)))
                raise
            except Exception as exc:  # noqa: BLE001
                attempt_sid = getattr(attempt, "session_id", None) or None
                fallback_reason = f"fork_resume_failed:{type(exc).__name__}"
                await _await_uninterruptible(attempt.close())
                if attempt_sid and attempt_sid != parent_sid and attempt_sid != resume_fork_id:
                    await _await_uninterruptible(cleanup_persistent_fork(_cleanup_meta_for(attempt_sid)))

        if harness is None:
            do_fork = bool(can_native_fork and parent_row is not None)
            harness = AcpSession(
                _build_spec(resume_sid=parent_row.vendor_session_id if do_fork else None, do_fork=do_fork),
                sign_in_guard=True,
                store=store,
                profile_id=profile_id,
            )
            harness.account = account
            await harness.start()
            _track_child_sid(getattr(harness, "session_id", None))
            forked = bool(harness.forked)
            if forked:
                mode = "native_fork"
            else:
                if do_fork:
                    fallback_reason = "acp_fork_unsupported"
                mode = "seeded_fallback" if prior_items else "fresh"

        if meta_out is not None:
            meta_out.update({
                "driver": driver_name,
                "model": model_name,
                "forked": forked,
                "fork_mode": mode,
                "fork_reason": None if forked else (fallback_reason or ("no_parent_history" if not prior_items else None)),
                "parent_turn_count": parent_turn_count,
                "parent_anchor_item_id": parent_anchor_item_id,
            })

        prompt_text = text if forked else _compose_fork_prompt(text, seed_items=prior_items, ctx_block=None)
        await harness.send(ev.TurnInput(
            uid=f"fork-{uuid.uuid4().hex}", text=prompt_text, images=[], opens_turn=True,
        ))
        async for delta in _stream_ephemeral_events(
            harness,
            parent_chat_id=parent_chat_id,
            driver_kind="antigravity",
            driver_name=driver_name,
            model_name=model_name,
            meta_out=meta_out,
            on_session_id=_track_child_sid,
        ):
            yield delta

        _track_child_sid(getattr(harness, "session_id", None))
        completed = True
        if observed_child_sid:
            if fork_state is not None:
                fork_state["driver"] = "antigravity"
                fork_state["vendor_session_id"] = observed_child_sid
                fork_state["cleanup_meta"] = _cleanup_meta_for(observed_child_sid)
    except TurnFailed:
        raise
    except NotReady as exc:
        _note_plan_error("antigravity", exc.error)
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error", error=exc.error.message, error_code=exc.error.error_type,
            forked=forked, driver=driver_name, model=model_name, fork_mode=mode,
            vendor_session_id=observed_child_sid or (getattr(harness, "session_id", None) if harness else None),
        )) from None
    except (SessionLost, OSError) as exc:
        err = getattr(exc, "error", None)
        if err is not None:
            _note_plan_error("antigravity", err)
            raise TurnFailed(TurnResult(
                chat_id=parent_chat_id, outcome="error", error=err.message, error_code=err.error_type,
                forked=forked, driver=driver_name, model=model_name, fork_mode=mode,
                vendor_session_id=observed_child_sid or (getattr(harness, "session_id", None) if harness else None),
            )) from None
        raise TurnFailed(TurnResult(
            chat_id=parent_chat_id, outcome="error",
            error=f"Antigravity stopped unexpectedly: {exc}", error_code="harness_error",
            forked=forked, driver=driver_name, model=model_name, fork_mode=mode,
            vendor_session_id=observed_child_sid or (getattr(harness, "session_id", None) if harness else None),
        )) from None
    finally:
        if harness is not None:
            _track_child_sid(getattr(harness, "session_id", None))
            await _await_uninterruptible(harness.close())
            _track_child_sid(getattr(harness, "session_id", None))
        if not completed and observed_child_sid and observed_child_sid != parent_sid:
            if observed_child_sid != resume_fork_id:
                await _await_uninterruptible(cleanup_persistent_fork(_cleanup_meta_for(observed_child_sid)))
            elif fork_state is not None and not fork_state.get("cleanup_meta"):
                fork_state["cleanup_meta"] = _cleanup_meta_for(observed_child_sid)


def _history_to_messages(prior_items: list) -> list[dict[str, str]]:
    """Convert tool-free parent ChatItem rows into OpenAI/Anthropic role-message dicts."""
    out: list[dict[str, str]] = []
    for item in prior_items:
        text = str(getattr(item, "message_text", None) or "")
        if not text.strip():
            continue
        itype = getattr(item, "item_type", "")
        if itype == "user_message":
            out.append({"role": "user", "content": text})
        elif itype == "assistant_message":
            out.append({"role": "assistant", "content": text})
    return out


async def stream_persistent_fork(
    profile_id: str,
    parent_chat_id: int,
    text: str,
    *,
    system_prompt: Optional[str] = None,
    resume_fork_id: Optional[str] = None,
    fork_state: Optional[dict] = None,
    thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    meta_out: Optional[dict] = None,
    allow_whole_fallback: bool = True,
):
    """Stream text deltas for a persistent, resumable per-slot fork off ``parent_chat_id``.

    Turn 1 (``resume_fork_id=None`` and no ``fork_state["pydantic_messages"]``) forks
    natively off the parent chat with ``include_parent_history=True`` and the parent's
    exact system prompt (prefix-cached), persisting the child session so Turn 2+
    (``resume_fork_id`` set or ``fork_state["pydantic_messages"]`` populated) continues
    the exact same forked thread across Claude, Antigravity (ACP), and Pydantic AI.
    """
    import contextlib

    from sqlalchemy import func

    from agent.v2.llm_options import agent_llm_options
    from core.profile_context import ProfileScope
    from database import Chat, ChatItem, RuntimeInput
    from llm import llm_completion, llm_stream_text
    from llm_correlation import llm_correlation_context
    from llm_http import StreamUnsupported
    from llm_resolver import ephemeral_plan_pacing, get_chat_llm_config, get_effective_llm_config

    from . import scoped
    from .actor import actors
    from .tool_calls import execution_workspace_dir

    with ProfileScope(profile_id):
        async with _db(profile_id).async_session_maker() as db_session:
            chat = await db_session.get(Chat, parent_chat_id)
            if chat is None or chat.deleted_at is not None:
                raise LookupError("no such chat")
            route = await chat_route(db_session, chat)
            if route is None:
                raise scoped.TurnFailed(scoped.TurnResult(
                    chat_id=parent_chat_id, outcome="error",
                    error="No model configured.", error_code="not_configured",
                ))
            kind = scoped.kind_of(chat)
            prompt = system_prompt if system_prompt is not None else await prompts.system_prompt(db_session, chat)
            workspace = str(execution_workspace_dir(chat)) if route.kind in ("claude", "antigravity") else ""
            floor = scoped.history_floor(chat)
            upto = int(await db_session.scalar(
                select(func.coalesce(func.max(ChatItem.id), 0)).where(ChatItem.chat_id == parent_chat_id)
            ) or 0)
            exclude = set((await db_session.execute(select(RuntimeInput.source_item_id).where(
                RuntimeInput.chat_id == parent_chat_id,
                RuntimeInput.state.in_(("queued", "sent", "dropped")),
                RuntimeInput.source_item_id.is_not(None),
            ))).scalars().all())
            all_history = await seeding.history(db_session, parent_chat_id)
            parent_revision = seeding.revision(all_history)
            prior_items = [i for i in all_history if i.id > floor and i.id <= upto and i.id not in exclude]
            claude_row = await sessions.current(db_session, parent_chat_id, driver="claude") if route.kind == "claude" else None
            acp_row = await sessions.current(db_session, parent_chat_id, driver="antigravity") if route.kind == "antigravity" else None

        eff_thinking = thinking if thinking is not None else (kind.thinking if kind is not None else False)
        agent_context = kind.correlation if kind is not None else "main"
        driver_name = getattr(route, "kind", None) or "pydantic_ai"
        model_name = getattr(route, "model_slug", None) or getattr(route, "model_id", None)
        parent_actor = actors.existing(profile_id, parent_chat_id)
        parent_busy = bool(parent_actor is not None and parent_actor.running)
        included_user_ids = [i.id for i in prior_items if i.item_type == "user_message"]
        parent_turn_count = len(included_user_ids)
        parent_anchor_item_id = included_user_ids[-1] if included_user_ids else None

        if route.kind == "claude":
            _check_plan_hold("claude", parent_chat_id)
            async with contextlib.aclosing(
                _stream_claude_persistent_fork(
                    profile_id=profile_id, parent_chat_id=parent_chat_id, route=route,
                    workspace=workspace, system_prompt=prompt, text=text, thinking=eff_thinking,
                    parent_row=claude_row, parent_revision=parent_revision, parent_busy=parent_busy,
                    prior_items=prior_items, parent_turn_count=parent_turn_count,
                    parent_anchor_item_id=parent_anchor_item_id,
                    resume_fork_id=resume_fork_id, fork_state=fork_state, meta_out=meta_out,
                )
            ) as stream:
                async for delta in stream:
                    yield delta
            return

        if route.kind == "antigravity":
            _check_plan_hold("antigravity", parent_chat_id)
            async with contextlib.aclosing(
                _stream_acp_persistent_fork(
                    profile_id=profile_id, parent_chat_id=parent_chat_id, route=route,
                    workspace=workspace, system_prompt=prompt, text=text, thinking=eff_thinking,
                    parent_row=acp_row, parent_revision=parent_revision, parent_busy=parent_busy,
                    prior_items=prior_items, parent_turn_count=parent_turn_count,
                    parent_anchor_item_id=parent_anchor_item_id,
                    resume_fork_id=resume_fork_id, fork_state=fork_state, meta_out=meta_out,
                )
            ) as stream:
                async for delta in stream:
                    yield delta
            return

        # Pydantic AI / HTTP providers: persistent in-memory branch anchored to parent ChatItem prefix.
        existing_msgs = list(fork_state.get("pydantic_messages") or []) if fork_state is not None else []
        resuming_pydantic = bool(existing_msgs)
        if resuming_pydantic:
            base_messages = existing_msgs
            fork_mode = "fork_resume"
            forked = True
        else:
            base_messages = []
            if prompt:
                base_messages.append({"role": "system", "content": prompt})
            history_msgs = _history_to_messages(prior_items)
            base_messages.extend(history_msgs)
            fork_mode = "prefix_snapshot" if history_msgs else "fresh"
            forked = bool(history_msgs)
        messages = [*base_messages, {"role": "user", "content": text}]
        if meta_out is not None:
            meta_out.update({
                "driver": driver_name,
                "model": model_name,
                "forked": forked,
                "fork_mode": fork_mode,
                "fork_reason": None if forked else "no_parent_history",
                "parent_turn_count": parent_turn_count,
                "parent_anchor_item_id": parent_anchor_item_id,
            })

        with ephemeral_plan_pacing():
            if route.role == "agent":
                config = await get_chat_llm_config(route.model_slug, role="agent", effort=route.effort)
            else:
                config = await get_effective_llm_config(route.role, route.project_id)
            cfg_window = getattr(config, "max_context_tokens", None)
            if meta_out is not None and isinstance(cfg_window, int) and cfg_window > 0:
                meta_out["context_window"] = cfg_window
            eff_max = max_tokens if (isinstance(max_tokens, int) and max_tokens > 0) else 4500
            eff_temp = float(temperature) if isinstance(temperature, (int, float)) else 0.65
            chunks: list[str] = []

            async def _complete_whole() -> str:
                resp = await llm_completion(
                    config,
                    messages,
                    max_tokens=eff_max,
                    temperature=eff_temp,
                    cacheable=True,
                    session_id=f"chat-{parent_chat_id}",
                    **agent_llm_options(enable_thinking=bool(eff_thinking)),
                )
                if meta_out is not None and getattr(resp, "usage", None) is not None:
                    meta_out["usage"] = resp.usage
                return resp.content or ""

            with llm_correlation_context(agent_context, chat_id=parent_chat_id):
                # The Anthropic API answers whole here; everything else streams (the Responses API
                # for an OpenAI key or the ChatGPT plan, /chat/completions for the rest).
                can_stream = getattr(config, "provider_kind", None) != "anthropic"
                if can_stream:
                    usage: dict = {}
                    try:
                        async with contextlib.aclosing(
                            llm_stream_text(
                                config,
                                messages,
                                max_tokens=eff_max,
                                temperature=eff_temp,
                                enable_thinking=bool(eff_thinking),
                                cacheable=True,
                                session_id=f"chat-{parent_chat_id}",
                                emit_thinking_heartbeat=True,
                                usage_out=usage,
                            )
                        ) as stream:
                            async for delta in stream:
                                if delta:
                                    chunks.append(delta)
                                yield delta
                        if meta_out is not None and usage:
                            meta_out["usage"] = usage
                    except StreamUnsupported:
                        if chunks or not allow_whole_fallback:
                            raise
                        reply = await _complete_whole()
                        if reply:
                            chunks.append(reply)
                            yield reply
                else:
                    if not allow_whole_fallback:
                        raise StreamUnsupported(getattr(config, "provider_kind", None) or "provider")
                    reply = await _complete_whole()
                    if reply:
                        chunks.append(reply)
                        yield reply

            full_reply = "".join(chunks)
            if fork_state is not None and full_reply.strip():
                fork_state["driver"] = driver_name
                fork_state["pydantic_messages"] = [*messages, {"role": "assistant", "content": full_reply}]


async def cleanup_persistent_fork(cleanup_meta: Optional[dict]) -> None:
    """Best-effort cleanup of a persisted child fork's vendor artifacts (never touches parent)."""
    if not isinstance(cleanup_meta, dict):
        return
    driver = cleanup_meta.get("driver")
    child_sid = cleanup_meta.get("vendor_session_id")
    parent_sid = cleanup_meta.get("parent_session_id")
    if not child_sid or child_sid == parent_sid:
        return
    try:
        if driver == "claude":
            config_dir = cleanup_meta.get("config_dir")
            cwd = cleanup_meta.get("cwd")
            if config_dir and cwd:
                sessions.remove_files(sessions.transcript_files(Path(config_dir), str(cwd), str(child_sid)))
        elif driver == "antigravity":
            from .drivers import acp

            program = cleanup_meta.get("program")
            store = cleanup_meta.get("store")
            declared = cleanup_meta.get("declared_env") or {}
            cwd = cleanup_meta.get("cwd")
            if program and store is not None:
                await acp.forget_session(str(program), store, str(child_sid), dict(declared), cwd=cwd)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        log.debug("couldn't clean up persistent fork", driver=driver, session_id=child_sid, exc_info=True)

