"""One actor per runtime chat: the only owner of its turns.

Every input reaches the actor through the durable queue (``inputs``). An
idle actor takes the queued inputs and runs one turn: it makes sure a
harness session is attached (resumed with a fresh token, or a new one seeded
from the chat items), sends the inputs as one user message with the context
block, and projects the harness's events into chat items until the turn
ends.

- Steers go to the harness at once, carrying our uuid. The harness echoing
  that uuid is the only evidence that a steer was taken in; the steer's chat
  item is written then. A steer echoed after the harness's last tool call
  opens a turn of its own: the actor reads on until each one's result is in.
  A steer with no echo by the end of the turn goes out again as the next turn
  (once: its uid dedupes it).
- A pause (``ask_user`` or a permission card) recorded by dispatch makes the
  actor interrupt the turn once the harness has committed that call's result
  (2 s fallback). The answer, written with its input in one transaction,
  starts the next turn.
- Stop runs under the actor's queue lock, which the loop also holds while it
  reads its inputs and starts a turn: Stop finds the turn, or the loop finds
  the inputs Stop held. It fences admission and, in one transaction, records
  each running job's decision (detach with "keep generating", otherwise
  kill), fences their generations, settles approved calls that haven't
  started as not run, and holds the chat's inputs (``held``, durable across
  a restart), all under the admission lock so no call is admitted between.
  It cancels a Claude start still in progress (the prompt never goes out),
  interrupts the harness, resolves open pauses and writes the stop marker.
  After a Stop (or a failed start) only a new user message, an answer or a
  retry starts a turn, and the held inputs go out with it.
- A turn whose harness fails (it can't start, or dies mid-turn) holds its
  inputs and retries them on a backoff (:data:`RETRY_BACKOFF_SECONDS`); after
  the last retry they wait for the next message. Never a tight retry loop.
- Watchdog: a turn whose harness goes silent (nothing from it, none of the
  chat's calls running) for :data:`SILENT_TURN_SECONDS` is ended the same way
  (``harness_stalled`` card, inputs held on the backoff; a turn that did
  nothing yet is retaken whole on a fresh session). A call still running when
  its turn ended (the harness gave up on it without a cancel) is settled:
  run_code moves to the background, anything else gets
  :data:`ORPHAN_LIMIT_SECONDS` and is then stopped (``call_stalled`` card),
  and the chat is told once it settles. Nothing stays "running" for good.
- A restart picks the work up (:mod:`.resume`): each turn holds a durable mark
  until it ends on its own, and from the moment the backend starts to stop
  (the stop signal, before uvicorn cancels the tool calls in flight) a turn
  cut off is neither failed nor held. At the next start, every chat whose
  mark is still open, or whose background work was lost, gets a ``<restart>``
  notice and a turn; the resumed chats start a few at a time.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from core.logging import get_logger

from . import admission, answers, chat_tasks, context_block, dispatch, errors, inputs, intents, seeding, sessions
from .drivers import base as ev
from .drivers.claude import ClaudeSession, SessionLost, ToolsNotConnected
from .ledger import DETACHABLE, OWN_LOOP, Receipt, ledger
from .mcp.grants import ChatGrant, grants
from .projection import Projection
from .routing import HARNESS_KINDS, Route, chat_route

log = get_logger(__name__)

PAUSE_COMMIT_FALLBACK_SECONDS = 2.0
STEER_GRACE_SECONDS = 3.0
IDLE_CLOSE_SECONDS = 600.0
# A failed turn's inputs are retried after these delays, then wait for the next message.
RETRY_BACKOFF_SECONDS = (5.0, 30.0, 120.0)
# Watchdog: a turn whose harness sends nothing for this long while none of the chat's calls
# runs is ended (typed error card, inputs held on the backoff above). Long enough for the
# slowest whole reply a model sends without streaming. Tests shorten it with STIMMA_SILENT_TURN_SECONDS.
SILENT_TURN_SECONDS = float(os.environ.get("STIMMA_SILENT_TURN_SECONDS") or 900.0)
# How often the watchdog looks while it waits for the harness.
WATCH_SECONDS = 30.0
# A call still running when its turn ended (the harness gave up on it without a cancel) is
# stopped after this long; one that finishes before tells the chat.
ORPHAN_LIMIT_SECONDS = 1800.0
# How often startup recovery asks again whether Stimma's tools are reachable.
SERVING_RETRY_SECONDS = 5.0
# How long forgetting a chat waits for its actor's loop to finish, and then for it to end once canceled.
END_WAIT_SECONDS = 15.0
CANCEL_WAIT_SECONDS = 5.0
# How long a Restart waits for an active turn to stop cleanly, then after force-closing its session.
RESTART_STOP_WAIT_SECONDS = 8.0
RESTART_FORCE_WAIT_SECONDS = 4.0
# A launch that declares one of these runs on its own key, not on the connection's sign-in.
OWN_KEY_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
STOP_MARKER_TEXT = "The user interrupted the current operation."
# Set once the backend begins to shut down: turns cut off from here on aren't failures (nothing is
# held, no error card); their turn marks stay open so the next start picks the work up.
_shutting_down = False


def shutting_down() -> bool:
    return _shutting_down


class QueueItemNotFound(Exception):
    """A queued follow-up could not be found."""


class QueueItemConflict(Exception):
    """A queued follow-up was already picked up, is not editable, or collided with another operation."""


class RestartTimeout(Exception):
    """An active turn could not stop cleanly in time for a restart."""


def _ws():
    from utils.websocket import ws_manager
    return ws_manager


def _db(profile_id: str):
    from database_registry import get_database_registry
    return get_database_registry().get_database(profile_id)


@dataclass
class TurnState:
    generation: int
    uid: str
    input_ids: list[int]
    projection: Projection
    sent_steers: dict[str, int] = field(default_factory=dict)  # uid -> input id
    accepted_steers: set[str] = field(default_factory=set)  # echoed
    awaiting: set[str] = field(default_factory=set)  # echoed, not yet in any result's taken_in
    accepted: bool = False
    paused: set[str] = field(default_factory=set)
    rate_limited: Optional[int] = None
    limit_hit: bool = False
    stopped: bool = False
    failed: bool = False  # the harness failed (start or mid-turn): its inputs are held and retried
    sent: bool = False  # the turn's prompt went out to the harness
    told: list[int] = field(default_factory=list)  # jobs whose late results this turn's prompt carries
    driver: str = ""  # the route kind this turn runs on, once known
    error: Optional[errors.TurnError] = None  # what ended it, when its harness failed or couldn't start
    blocked: Optional[str] = None  # a scoped chat's turn that couldn't start (why)
    item_floor: Optional[int] = None  # a scoped chat's last item when this turn started (its output comes after)
    delegated: bool = False
    source_item_id: Optional[int] = None  # first user_message ChatItem.id in this turn's input batch
    started: float = field(default_factory=time.monotonic)


class ChatActor:
    def __init__(self, profile_id: str, chat_id: int) -> None:
        self.key = (profile_id, chat_id)
        self.profile_id = profile_id
        self.chat_id = chat_id
        self.wake = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self.session: Optional[ClaudeSession] = None
        self.grant: Optional[ChatGrant] = None
        self.route: Optional[Route] = None
        self.session_row_id: Optional[int] = None
        self.generation = 0
        self.turn: Optional[TurnState] = None
        self.stopped = False
        self.ended = False  # forgotten (the chat was deleted): no further turn starts
        # Held by the loop while it reads the queue and starts a turn, and by Stop/queue mutations:
        # a Stop either finds the turn or holds the inputs before the loop reads them.
        self._queue_lock = asyncio.Lock()
        # Serializes multi-step control operations like Restart so overlapping restarts never interleave.
        self._control_lock = asyncio.Lock()
        self._stop_seq = 0  # incremented by explicit Stop; an in-flight Restart aborts if this changes
        self._restarting = False  # barrier held across restart unwind so no competing turn reopens admission
        self._reserved_uid: Optional[str] = None  # queued item currently claimed by an in-flight Restart
        self._failures = 0  # failed turns in a row
        self._retry: Optional[asyncio.TimerHandle] = None
        self._retry_seq = 0  # a retry that fired after being superseded does nothing
        self._retried: set[int] = set()  # inputs the last automatic retry released
        self._starting: Optional[asyncio.Task] = None
        self.tools_lost = False
        self.context_digest: Optional[str] = None
        self.context_version = 0
        # What the warm process was started with (sessions.fingerprint), and the
        # sign-in it ran under when Stimma knew it.
        self.fingerprint: Optional[str] = None
        self.account: Optional[str] = None
        self.turn_history: Optional[list] = None  # the chat history as it was when this turn started
        self._idle_close: Optional[asyncio.TimerHandle] = None
        self.turn_done = asyncio.Event()
        self._settling: set[asyncio.Task] = set()  # calls left running by their turn, being settled
        self.scope_kind: Optional[str] = None  # a scoped chat's kind (``scoped``): hidden, owner-driven

    # -- outside entry points ---------------------------------------------------

    @property
    def running(self) -> bool:
        return self.turn is not None

    def signal(self) -> None:
        if self.ended or _shutting_down:
            return
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name=f"chat-actor-{self.chat_id}")

    async def wake_after_kept(self) -> None:
        """Work kept going past a Stop ("keep generating") finished: it ends the Stop's hold.

        The person chose to keep it, so its notification starts a turn like any
        background finish. Messages the Stop held still wait for the person.
        """
        async with self._queue_lock:
            if self.stopped and self.turn is None and not self._restarting:
                self.stopped = False
        self.signal()

    async def steer(self, steer_id: str, payload: dict) -> bool:
        """Deliver a message into the running turn. False when no turn runs (or it was stopped)."""
        from core.profile_context import ProfileScope

        send_now = False
        text = ""
        row_id = None
        queue_items = None
        queue_version = 0
        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                turn = self.turn
                if turn is None or turn.stopped or self._restarting:
                    return False
                async with _db(self.profile_id).async_session_maker() as session:
                    if await inputs.exists(session, self.chat_id, steer_id):
                        return True
                    send_now = self.session is not None and turn.sent
                    row = inputs.new(self.chat_id, "steer", steer_id, payload)
                    if send_now:
                        row.state = "sent"
                        row.generation = turn.generation
                    session.add(row)
                    await session.commit()
                    row_id = row.id
                    if send_now:
                        turn.sent_steers[steer_id] = row.id
                        text = await self._render(session, [row], include_artifact_context=True)
                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
            await _ws().broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
            if send_now and self.session is not None:
                try:
                    await self.session.send(ev.TurnInput(uid=steer_id, text=text, opens_turn=False))
                except Exception:  # noqa: BLE001 - it goes out with the next turn instead
                    log.warning("steer couldn't be sent; it goes with the next turn", chat=self.chat_id)
                    async with self._queue_lock:
                        async with _db(self.profile_id).async_session_maker() as session:
                            await inputs.mark(session, [row_id], "queued")
                            queue_items = await inputs.queue_snapshot(session, self.chat_id)
                            queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                    await _ws().broadcast("chat_queue_updated", {
                        "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                    })
                    self.signal()
        return True

    async def _flush_pending_steers(self, turn: TurnState) -> None:
        """Deliver steers that arrived while this turn's session was still starting up."""
        to_send: list[tuple[int, str, str]] = []
        async with self._queue_lock:
            if turn is not self.turn or turn.stopped or self.session is None or not turn.sent:
                return
            async with _db(self.profile_id).async_session_maker() as session:
                pending = await inputs.queued(session, self.chat_id, kinds=("steer",))
                fresh = [r for r in pending if r.input_uid not in turn.sent_steers]
                if not fresh:
                    return
                for row in fresh:
                    row.state = "sent"
                    row.generation = turn.generation
                    turn.sent_steers[row.input_uid] = row.id
                await session.commit()
                for row in fresh:
                    to_send.append((row.id, row.input_uid,
                                    await self._render(session, [row], include_artifact_context=True)))
        for row_id, uid, text in to_send:
            if turn.stopped or self.session is None:
                break
            try:
                await self.session.send(ev.TurnInput(uid=uid, text=text, opens_turn=False))
            except Exception:  # noqa: BLE001 - goes out with the next turn instead
                log.warning("startup steer couldn't be sent; it goes with the next turn", chat=self.chat_id)
                async with _db(self.profile_id).async_session_maker() as session:
                    await inputs.mark(session, [row_id], "queued")

    async def _materialize_user_item(self, session, chat, payload: dict, *, queued_input_id: Optional[str] = None,
                                     requester_id: Optional[int] = None):
        """Create a persisted user_message ChatItem with attachments, media_actions, and selected media."""
        from database import ChatItem
        from media_actions import note_for_next_message
        from .chats import attach_media

        created_at = datetime.utcnow()
        metadata = dict(payload.get("item_metadata") or {})
        if queued_input_id:
            metadata["queued_input_id"] = queued_input_id
        note = await note_for_next_message(session, chat.id, chat.created_at, created_at)
        if note:
            metadata["media_actions"] = note
        selected_media_ids = payload.get("selected_media_ids") or None
        item = ChatItem(
            chat_id=self.chat_id,
            item_type="user_message",
            message_text=payload.get("message_text"),
            media_ids=json.dumps(selected_media_ids) if selected_media_ids else None,
            item_metadata=json.dumps(metadata) if metadata else None,
            created_at=created_at,
        )
        session.add(item)
        await session.flush()
        await attach_media(session, chat, item, selected_media_ids)
        await chat_tasks.begin(session, chat, item, requester_id=requester_id or metadata.get("agent_from"))
        chat.updated_at = created_at
        return item

    async def _collect_auto_name_task(self, session, chat, payload: dict) -> Optional[dict]:
        """Prepare auto_name_chat parameters when this is one of the chat's first 3 user messages."""
        from sqlalchemy import and_, select
        from database import ChatItem

        if chat.parent_chat_id or (payload.get("item_metadata") or {}).get("agent_from"):
            return None  # A named assignment keeps its title through revisions.
        message_text = payload.get("message_text") or ""
        selected_media_ids = payload.get("selected_media_ids") or None
        has_naming_context = bool(message_text.strip()) or bool(selected_media_ids)
        if not has_naming_context:
            return None
        rows = (await session.execute(
            select(ChatItem.id, ChatItem.message_text)
            .where(and_(ChatItem.chat_id == self.chat_id, ChatItem.item_type == "user_message"))
            .order_by(ChatItem.id)
        )).fetchall()
        user_msg_count = len(rows)
        if user_msg_count > 3:
            return None
        msg_texts = [m.message_text for m in rows if m.message_text]
        return {
            "chat_id": self.chat_id,
            "user_message": message_text,
            "profile_id": self.profile_id,
            "selected_media_ids": selected_media_ids,
            "user_messages": msg_texts if user_msg_count > 1 else None,
            "current_name": chat.name if user_msg_count > 1 else None,
        }

    def _spawn_auto_name(self, info: Optional[dict]) -> None:
        if not info:
            return
        from routes.chats import auto_name_chat
        asyncio.create_task(auto_name_chat(**info))

    async def enqueue(self, payload: dict, *, mode: str = "queue", input_uid: Optional[str] = None,
                      requester_id: Optional[int] = None) -> dict:
        """Persist a follow-up in SQLite (mode='queue') or steer/send immediately (mode='steer')."""
        from core.profile_context import ProfileScope
        from database import Chat

        uid = input_uid or f"q-{uuid.uuid4().hex}"
        if mode not in ("queue", "steer"):
            raise ValueError(f"unsupported queue mode {mode!r}")

        with ProfileScope(self.profile_id):
            if mode == "steer":
                send_now = False
                steer_row_id = None
                steer_text = ""
                created_item_dict = None
                auto_name_info = None
                queue_items = None
                queue_version = 0
                async with self._queue_lock:
                    if self.ended:
                        raise QueueItemConflict("Chat is no longer active")
                    turn = self.turn
                    async with _db(self.profile_id).async_session_maker() as session:
                        existing = await inputs.get_by_uid(session, self.chat_id, uid)
                        if existing is not None:
                            return {
                                "status": "steered" if existing.kind == "steer" else "queued",
                                "item": inputs.serialize_queue_item(existing),
                                "items": await inputs.queue_snapshot(session, self.chat_id),
                                "queue_version": inputs.current_queue_version(self.chat_id, self.profile_id),
                            }
                        chat = await session.get(Chat, self.chat_id)
                        if chat is None or chat.deleted_at is not None:
                            raise QueueItemNotFound("Chat not found")
                        if requester_id and await admission.open_pause(session, chat.id):
                            raise QueueItemConflict("This chat is waiting for an answer")
                        if (turn is not None and not turn.stopped) or self._restarting:
                            steer_payload = dict(payload)
                            selected_media_ids = steer_payload.get("selected_media_ids") or None
                            if selected_media_ids and not steer_payload.get("workspace_files"):
                                from agent.v2.service import _copy_media_to_workspace
                                copied = await _copy_media_to_workspace(
                                    selected_media_ids, self.chat_id, session, chat.project_id
                                )
                                if copied:
                                    steer_payload["workspace_files"] = copied
                            send_now = (not self._restarting) and self.session is not None and turn is not None and turn.sent
                            row = inputs.new(self.chat_id, "steer", uid, steer_payload)
                            if send_now:
                                row.state = "sent"
                                row.generation = turn.generation
                            session.add(row)
                            await session.commit()
                            steer_row_id = row.id
                            if send_now:
                                turn.sent_steers[uid] = row.id
                                steer_text = await self._render(session, [row], include_artifact_context=True)
                            serialized = inputs.serialize_queue_item(row)
                            queue_items = await inputs.queue_snapshot(session, self.chat_id)
                            queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                            status = "steered"
                        else:
                            # Turn already ended (or idle): materialize and start immediately.
                            item = await self._materialize_user_item(session, chat, payload, queued_input_id=uid,
                                                                     requester_id=requester_id)
                            user_payload = ({"artifact_context": payload["artifact_context"]}
                                            if payload.get("artifact_context") else {})
                            row = inputs.new(self.chat_id, "user", uid, user_payload, source_item_id=item.id)
                            session.add(row)
                            await session.commit()
                            await session.refresh(item)
                            created_item_dict = item.to_dict()
                            serialized = created_item_dict
                            auto_name_info = await self._collect_auto_name_task(session, chat, payload)
                            queue_items = await inputs.queue_snapshot(session, self.chat_id)
                            queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                            self.stopped = False
                            status = "sent"
                if created_item_dict is not None:
                    await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": created_item_dict})
                    await _ws().broadcast("chat_queue_updated", {
                        "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                    })
                    self._spawn_auto_name(auto_name_info)
                    self.signal()
                else:
                    await _ws().broadcast("chat_queue_updated", {
                        "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                    })
                    if send_now and self.session is not None:
                        try:
                            await self.session.send(ev.TurnInput(uid=uid, text=steer_text, opens_turn=False))
                        except Exception:  # noqa: BLE001 - goes out with the next turn instead
                            log.warning("steer couldn't be sent; it goes with the next turn", chat=self.chat_id)
                            async with self._queue_lock:
                                async with _db(self.profile_id).async_session_maker() as session:
                                    await inputs.mark(session, [steer_row_id], "queued")
                                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                            await _ws().broadcast("chat_queue_updated", {
                                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                            })
                            self.signal()
                return {
                    "status": status, "item": serialized, "items": queue_items, "queue_version": queue_version,
                }

            # mode == "queue"
            should_signal = False
            queue_version = 0
            async with self._queue_lock:
                if self.ended:
                    raise QueueItemConflict("Chat is no longer active")
                async with _db(self.profile_id).async_session_maker() as session:
                    existing = await inputs.get_by_uid(session, self.chat_id, uid)
                    if existing is not None:
                        return {
                            "status": "queued",
                            "item": inputs.serialize_queue_item(existing),
                            "items": await inputs.queue_snapshot(session, self.chat_id),
                            "queue_version": inputs.current_queue_version(self.chat_id, self.profile_id),
                        }
                    chat = await session.get(Chat, self.chat_id)
                    if chat is None or chat.deleted_at is not None:
                        raise QueueItemNotFound("Chat not found")
                    if requester_id and await admission.open_pause(session, chat.id):
                        raise QueueItemConflict("This chat is waiting for an answer")
                    current = [r for r in await inputs.pending_queue(session, self.chat_id)
                               if inputs.is_queued_followup(r)]
                    next_pos = max((inputs.sort_key(r)[0] for r in current), default=0) + 1 if current else None
                    row = inputs.new(self.chat_id, "followup", uid, dict(payload), position=next_pos)
                    if self.stopped and not self._restarting:
                        row.state = "held"
                    session.add(row)
                    await session.commit()
                    await session.refresh(row)
                    serialized = inputs.serialize_queue_item(row)
                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                    should_signal = row.state == "queued" and not self._restarting
            await _ws().broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
            if should_signal:
                self.signal()
            return {"status": "queued", "item": serialized, "items": queue_items, "queue_version": queue_version}

    async def edit_queued(
        self,
        input_uid: str,
        *,
        message_text: Optional[str] = None,
        item_metadata: Optional[dict] = None,
        update_attachments: bool = False,
        selected_media_ids: Optional[list[int]] = None,
        update_selected_media: bool = False,
        artifact_context: Optional[dict] = None,
        update_artifact_context: bool = False,
    ) -> dict:
        """Edit a queued follow-up in place; 409 if it was already picked up by a turn."""
        from core.profile_context import ProfileScope

        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                async with _db(self.profile_id).async_session_maker() as session:
                    row = await inputs.get_by_uid(session, self.chat_id, input_uid)
                    if row is None:
                        raise QueueItemNotFound("Queued message not found")
                    if not inputs.is_editable_followup(row) or row.input_uid == self._reserved_uid:
                        raise QueueItemConflict("Queued message has already been picked up")
                    data = inputs.payload(row)
                    if message_text is not None:
                        data["message_text"] = message_text
                    if update_attachments:
                        data["item_metadata"] = item_metadata or {}
                    if update_selected_media:
                        data["selected_media_ids"] = list(selected_media_ids or [])
                    if update_artifact_context:
                        data["artifact_context"] = artifact_context
                    text_val = (data.get("message_text") or "").strip()
                    atts = (data.get("item_metadata") or {}).get("attachments") or []
                    sel_media = data.get("selected_media_ids") or []
                    if not text_val and not atts and not sel_media:
                        raise ValueError("Queued message cannot be empty")
                    row.payload = json.dumps(data, default=str)
                    await session.commit()
                    await session.refresh(row)
                    serialized = inputs.serialize_queue_item(row)
                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
            await _ws().broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
            return {"item": serialized, "items": queue_items, "queue_version": queue_version}

    async def delete_queued(
        self,
        input_uid: str,
        *,
        recall: bool = False,
        recall_token: Optional[str] = None,
    ) -> dict:
        """Remove a queued follow-up; 409 if it was already picked up by a turn.

        When ``recall=True``, marks the row ``recalled`` (instead of ``dropped``)
        and includes ``recalled_id`` in the ``chat_queue_updated`` broadcast so
        clients reloading mid-request can reconcile against a definitive server
        outcome rather than queue absence alone.
        """
        from core.profile_context import ProfileScope

        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                async with _db(self.profile_id).async_session_maker() as session:
                    row = await inputs.get_by_uid(session, self.chat_id, input_uid)
                    if row is None:
                        raise QueueItemNotFound("Queued message not found")
                    if not inputs.is_editable_followup(row) or row.input_uid == self._reserved_uid:
                        raise QueueItemConflict("Queued message has already been picked up")
                    deleted_item = inputs.serialize_queue_item(row)
                    row.state = "recalled" if recall else "dropped"
                    # The response still returns the original message. Only the
                    # token is used for reconciliation after a lost response.
                    row.payload = json.dumps({"_recall_token": recall_token} if recall and recall_token else {})
                    row.deleted_at = datetime.utcnow()
                    await session.commit()
                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
            ws_payload: dict = {
                "chat_id": self.chat_id,
                "items": queue_items,
                "queue_version": queue_version,
            }
            if recall:
                ws_payload["recalled_id"] = input_uid
                if recall_token:
                    ws_payload["recall_token"] = recall_token
            await _ws().broadcast("chat_queue_updated", ws_payload)
            return {
                "deleted": deleted_item,
                "recalled": recall,
                "items": queue_items,
                "queue_version": queue_version,
            }

    async def reorder_queued(self, ordered_ids: list[str]) -> dict:
        """Persist a new ordering for editable queued follow-ups; 409 if any named item was already picked up."""
        from core.profile_context import ProfileScope

        if len(ordered_ids) != len(set(ordered_ids)):
            raise ValueError("Duplicate ids in queue order")

        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                async with _db(self.profile_id).async_session_maker() as session:
                    editable = [
                        r for r in await inputs.pending_queue(session, self.chat_id)
                        if inputs.is_editable_followup(r) and r.input_uid != self._reserved_uid
                    ]
                    by_uid = {r.input_uid: r for r in editable}
                    missing = [uid for uid in ordered_ids if uid not in by_uid]
                    if missing:
                        raise QueueItemConflict("Queue changed while reordering; an item is no longer editable")
                    reordered = [by_uid[uid] for uid in ordered_ids]
                    remaining = [r for r in editable if r.input_uid not in set(ordered_ids)]
                    for idx, row in enumerate(reordered + remaining, start=1):
                        row.position = idx
                    await session.commit()
                    queue_items = await inputs.queue_snapshot(session, self.chat_id)
                    queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
            await _ws().broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
            return {"items": queue_items, "queue_version": queue_version}

    async def promote_queued_to_steer(self, input_uid: str) -> dict:
        """Promote an editable queued follow-up to an immediate steer (or send now if idle)."""
        from core.profile_context import ProfileScope
        from database import Chat

        send_now = False
        steer_row_id = None
        steer_text = ""
        created_item_dict = None
        auto_name_info = None
        queue_items = None
        queue_version = 0
        status = "steered"

        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                if self.ended:
                    raise QueueItemConflict("Chat is no longer active")
                turn = self.turn
                async with _db(self.profile_id).async_session_maker() as session:
                    row = await inputs.get_by_uid(session, self.chat_id, input_uid)
                    if row is None:
                        raise QueueItemNotFound("Queued message not found")
                    if not inputs.is_editable_followup(row) or row.input_uid == self._reserved_uid:
                        raise QueueItemConflict("Queued message has already been picked up")
                    chat = await session.get(Chat, self.chat_id)
                    if chat is None or chat.deleted_at is not None:
                        raise QueueItemNotFound("Chat not found")
                    data = inputs.payload(row)
                    if (turn is not None and not turn.stopped) or self._restarting:
                        selected_media_ids = data.get("selected_media_ids") or None
                        if selected_media_ids and not data.get("workspace_files"):
                            from agent.v2.service import _copy_media_to_workspace
                            copied = await _copy_media_to_workspace(
                                selected_media_ids, self.chat_id, session, chat.project_id
                            )
                            if copied:
                                data["workspace_files"] = copied
                                row.payload = json.dumps(data, default=str)
                        row.kind = "steer"
                        send_now = (not self._restarting) and self.session is not None and turn is not None and turn.sent
                        if send_now:
                            row.state = "sent"
                            row.generation = turn.generation
                        else:
                            row.state = "queued"
                        await session.commit()
                        steer_row_id = row.id
                        if send_now:
                            turn.sent_steers[row.input_uid] = row.id
                            steer_text = await self._render(session, [row], include_artifact_context=True)
                        queue_items = await inputs.queue_snapshot(session, self.chat_id)
                        queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                        status = "steered"
                    else:
                        item = await self._materialize_user_item(
                            session, chat, data, queued_input_id=row.input_uid
                        )
                        row.kind = "user"
                        row.source_item_id = item.id
                        row.state = "queued"
                        await session.commit()
                        await session.refresh(item)
                        created_item_dict = item.to_dict()
                        auto_name_info = await self._collect_auto_name_task(session, chat, data)
                        queue_items = await inputs.queue_snapshot(session, self.chat_id)
                        queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                        self.stopped = False
                        status = "sent"
            if created_item_dict is not None:
                await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": created_item_dict})
                await _ws().broadcast("chat_queue_updated", {
                    "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                })
                self._spawn_auto_name(auto_name_info)
                self.signal()
            else:
                await _ws().broadcast("chat_queue_updated", {
                    "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                })
                if send_now and self.session is not None:
                    try:
                        await self.session.send(ev.TurnInput(uid=input_uid, text=steer_text, opens_turn=False))
                    except Exception:  # noqa: BLE001 - goes out with the next turn instead
                        log.warning("promoted steer couldn't be sent; it goes with the next turn", chat=self.chat_id)
                        async with self._queue_lock:
                            async with _db(self.profile_id).async_session_maker() as session:
                                await inputs.mark(session, [steer_row_id], "queued")
                                queue_items = await inputs.queue_snapshot(session, self.chat_id)
                                queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                        await _ws().broadcast("chat_queue_updated", {
                            "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                        })
                        self.signal()
        result: dict = {"status": status, "items": queue_items, "queue_version": queue_version}
        if created_item_dict is not None:
            result["item"] = created_item_dict
        return result

    async def restart(
        self,
        *,
        input_uid: Optional[str] = None,
        payload: Optional[dict] = None,
        keep_generating: bool = False,
        requester_id: Optional[int] = None,
    ) -> dict:
        """Stop the active turn cleanly (preserving stop/fence semantics) and start the next turn with this message.

        Other queued follow-ups stay queued and drain automatically after the restarted turn completes.
        """
        from core.profile_context import ProfileScope
        from database import Chat, ChatItem

        if (input_uid is None) == (payload is None):
            raise ValueError("restart requires exactly one of input_uid or payload")

        async with self._control_lock:
            with ProfileScope(self.profile_id):
                committed = False
                was_running = False
                reserved = False
                restarting_set = False
                try:
                    async with self._queue_lock:
                        if self.ended:
                            raise QueueItemConflict("Chat is no longer active")
                        if input_uid is not None:
                            async with _db(self.profile_id).async_session_maker() as session:
                                row = await inputs.get_by_uid(session, self.chat_id, input_uid)
                                if row is None:
                                    raise QueueItemNotFound("Queued message not found")
                                if not inputs.is_editable_followup(row) or row.input_uid == self._reserved_uid:
                                    raise QueueItemConflict("Queued message has already been picked up")
                            self._reserved_uid = input_uid
                            reserved = True
                        if requester_id:
                            async with _db(self.profile_id).async_session_maker() as session:
                                if await admission.open_pause(session, self.chat_id):
                                    raise QueueItemConflict("This chat is waiting for an answer")
                        stop_seq_before = self._stop_seq
                        # Hold the restart barrier until the replacement input commits so no competing
                        # send/promotion can open a turn and clear the stop fence during unwind.
                        self._restarting = True
                        restarting_set = True
                        turn, was_running, not_run, fenced, _queue_items = await self._stop_locked(
                            keep_generating=keep_generating,
                            exclude_followups=True,
                            mark_stopped=False,
                        )
                    # Apply Stop side effects only after reserving the queued item (if any).
                    from agent.v2.timers import end_timers, note_stop
                    from agent.v2.tool_permission_gate import close_chat_requests
                    note_stop(self.chat_id)
                    close_chat_requests(self.chat_id, delegated_only=True)
                    async with _db(self.profile_id).async_session_maker() as session:
                        await end_timers(session, self.chat_id, reason="stopped")

                    for item in not_run:
                        await _ws().broadcast("chat_item_updated", {"chat_id": self.chat_id, "item": item.to_dict()})
                    starting = self._starting
                    if starting is not None and not starting.done():
                        starting.cancel()
                    if self.session is not None and turn is not None and turn.sent:
                        with suppress(Exception):
                            await self.session.interrupt()
                    if fenced:
                        await intents.cancel_for_stop(self.profile_id, fenced)
                    if was_running:
                        await self._wait_turn_unwind()
                    async with _db(self.profile_id).async_session_maker() as session:
                        await self._resolve_pauses(session, approved=False, interrupted=True)
                        if was_running:
                            marker = ChatItem(
                                chat_id=self.chat_id,
                                item_type="user_message",
                                message_text=STOP_MARKER_TEXT,
                                item_metadata=json.dumps({"stop_event": True}),
                            )
                            session.add(marker)
                            chat = await session.get(Chat, self.chat_id)
                            if chat is not None:
                                chat.updated_at = datetime.utcnow()
                            await session.commit()
                            await _ws().broadcast(
                                "chat_item_created", {"chat_id": self.chat_id, "item": marker.to_dict()}
                            )
                    if was_running:
                        await _ws().broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "cancelled"})

                    async with self._queue_lock:
                        if self.ended or self._stop_seq != stop_seq_before:
                            raise QueueItemConflict("Restart cancelled because the chat was stopped")
                        async with _db(self.profile_id).async_session_maker() as session:
                            chat = await session.get(Chat, self.chat_id)
                            if chat is None or chat.deleted_at is not None:
                                raise QueueItemNotFound("Chat not found")
                            if input_uid is not None:
                                row = await inputs.get_by_uid(session, self.chat_id, input_uid)
                                if row is None or not inputs.is_editable_followup(row):
                                    raise QueueItemConflict("Queued message is no longer available")
                                msg_payload = inputs.payload(row)
                                item = await self._materialize_user_item(
                                    session, chat, msg_payload, queued_input_id=row.input_uid
                                )
                                row.kind = "user"
                                row.source_item_id = item.id
                                row.state = "queued"
                            else:
                                msg_payload = dict(payload or {})
                                item = await self._materialize_user_item(session, chat, msg_payload, requester_id=requester_id)
                                user_payload = ({"artifact_context": msg_payload["artifact_context"]}
                                                if msg_payload.get("artifact_context") else {})
                                session.add(inputs.new(
                                    self.chat_id, "user", f"item-{item.id}", user_payload, source_item_id=item.id
                                ))
                            await session.commit()
                            await session.refresh(item)
                            created_item_dict = item.to_dict()
                            auto_name_info = await self._collect_auto_name_task(session, chat, msg_payload)
                            queue_items = await inputs.queue_snapshot(session, self.chat_id)
                            queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                            self.stopped = False
                            self._restarting = False
                            committed = True
                    await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": created_item_dict})
                    await _ws().broadcast("chat_queue_updated", {
                        "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                    })
                    self._spawn_auto_name(auto_name_info)
                    self.signal()
                    return {
                        "item": created_item_dict,
                        "items": queue_items,
                        "queue_version": queue_version,
                        "interrupted": was_running,
                    }
                finally:
                    should_wake = False
                    if reserved or (restarting_set and not committed):
                        async with self._queue_lock:
                            if reserved and self._reserved_uid == input_uid:
                                self._reserved_uid = None
                            if restarting_set and not committed:
                                self._restarting = False
                                if (was_running or self.turn is not None) and not self.ended:
                                    self.stopped = True
                                should_wake = not self.ended and not self.stopped
                    if should_wake:
                        self.signal()

    async def _wait_turn_unwind(self) -> None:
        """Wait for an interrupted turn to unwind; force-close its session once if hung."""
        if self.turn is None:
            return
        with suppress(asyncio.TimeoutError):
            async with asyncio.timeout(RESTART_STOP_WAIT_SECONDS):
                while self.turn is not None:
                    await asyncio.shield(self.turn_done.wait())
                    await asyncio.sleep(0)
        if self.turn is None:
            return
        log.warning("active turn did not unwind after interrupt; force-closing harness session", chat=self.chat_id)
        with suppress(Exception):
            await self.close()
        with suppress(asyncio.TimeoutError):
            async with asyncio.timeout(RESTART_FORCE_WAIT_SECONDS):
                while self.turn is not None:
                    await asyncio.shield(self.turn_done.wait())
                    await asyncio.sleep(0)
        if self.turn is not None:
            raise RestartTimeout("Active turn did not stop in time")

    def pause_recorded(self, tool_use_id: str) -> None:
        turn = self.turn
        if turn is None:
            return
        turn.paused.add(tool_use_id)
        asyncio.get_running_loop().call_later(
            PAUSE_COMMIT_FALLBACK_SECONDS, lambda: asyncio.create_task(self._interrupt_for_pause()))

    async def _interrupt_for_pause(self) -> None:
        if self.turn is not None and self.turn.paused and self.session is not None:
            await self.session.interrupt()

    async def _stop_locked(
        self,
        *,
        keep_generating: bool,
        exclude_followups: bool = False,
        mark_stopped: bool = True,
    ):
        """Fence admission, stop running jobs, and hold inputs. Caller holds ``self._queue_lock``."""
        gate = admission.gate(self.key)
        turn = self.turn
        was_running = turn is not None
        if mark_stopped:
            self.stopped = True
        if turn is not None:
            turn.stopped = True
        self._cancel_retry()
        # Under the lock admission holds while it admits a call: a call is either
        # admitted (and then swept here) or sees the fence; nothing slips between.
        async with gate.lock:
            admission.fence(self.key, "stop")
            async with _db(self.profile_id).async_session_maker() as session:
                # One transaction: the jobs' decision, their generations' fence, approved
                # calls that never started, and the held inputs.
                stopped_jobs = await ledger.set_decision(session, self.chat_id,
                                                         "detach" if keep_generating else "kill")
                # A hard Stop fences the stopped jobs' generations at the queue first.
                fenced = [] if keep_generating else await intents.fence_for_stop(session, stopped_jobs)
                unstarted = await ledger.cancel_unstarted(session, self.chat_id)
                not_run = await answers.mark_not_run(session, self.chat_id, unstarted)
                await inputs.hold(session, self.chat_id, exclude_followups=exclude_followups)
                if mark_stopped:
                    await inputs.drop_agent_inputs(session, self.chat_id)
                    from . import resume
                    await resume.stop_mark(session, self.chat_id)
                await session.commit()
                for item in not_run:
                    await session.refresh(item)
                queue_items = await inputs.queue_snapshot(session, self.chat_id)
            await ledger.cancel_chat(self.key, keep_generating=bool(keep_generating))
        return turn, was_running, not_run, fenced, queue_items

    async def stop(self, *, keep_generating: bool, stop_marker: bool = True,
                   assignment_id: Optional[int] = None, cancel_reason: Optional[str] = None) -> bool:
        from core.profile_context import ProfileScope

        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                if assignment_id is not None and not await chat_tasks.claim_cancel(self.chat_id, assignment_id, cancel_reason):
                    return False  # A late cancel must never interrupt a subsequent assignment.
                self._stop_seq += 1
                turn, was_running, not_run, fenced, queue_items = await self._stop_locked(
                    keep_generating=keep_generating,
                    exclude_followups=False,
                    mark_stopped=True,
                )
                queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
                children = await chat_tasks.stop_snapshot(
                    self.chat_id, claimed=assignment_id is not None, keep_generating=keep_generating)
            for item in not_run:
                await _ws().broadcast("chat_item_updated", {"chat_id": self.chat_id, "item": item.to_dict()})
            await _ws().broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
            starting = self._starting
            if starting is not None and not starting.done():
                starting.cancel()  # Claude is still starting: the prompt never goes out
            if self.session is not None and turn is not None and turn.sent:
                await self.session.interrupt()
            if fenced:
                # Then cancels each one the queue already has, submit_job returned or not.
                await intents.cancel_for_stop(self.profile_id, fenced)
            if self.task is not None and was_running:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(self.turn_done.wait()), 5)
            async with _db(self.profile_id).async_session_maker() as session:
                await self._resolve_pauses(session, approved=False, interrupted=True)
                if stop_marker:
                    from database import Chat, ChatItem
                    marker = ChatItem(chat_id=self.chat_id, item_type="user_message", message_text=STOP_MARKER_TEXT,
                                      item_metadata=json.dumps({"stop_event": True}))
                    session.add(marker)
                    chat = await session.get(Chat, self.chat_id)
                    if chat is not None:
                        chat.updated_at = datetime.utcnow()
                    await session.commit()
                    await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": marker.to_dict()})
            await chat_tasks.cancel_children(self.chat_id, children, keep_generating=keep_generating)
            await _ws().broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "cancelled"})
        return was_running

    async def end(self) -> bool:
        """This actor is forgotten (its chat was deleted): the running turn stops and no other one starts.

        A Claude start still in progress is canceled, a pending retry and the
        idle close are dropped, and the loop is waited for, so input still in
        the queue never runs as one more turn on a fresh session. The inputs
        themselves are left as they are (deleting the chat drops them).
        Returns False when the loop still runs after being canceled.
        """
        self.ended = True
        self._cancel_retry()
        if self._idle_close is not None:
            self._idle_close.cancel()
            self._idle_close = None
        if self.turn is not None:
            try:
                await self.stop(keep_generating=False, stop_marker=False)
            except Exception:  # noqa: BLE001 - the loop is canceled below if it doesn't end
                log.exception("couldn't stop a forgotten chat's turn", chat=self.chat_id)
        starting = self._starting
        if starting is not None and not starting.done():
            starting.cancel()
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            await asyncio.wait({task}, timeout=END_WAIT_SECONDS)
            if not task.done():
                log.warning("a forgotten chat's actor didn't end in time", chat=self.chat_id)
                task.cancel()
                await asyncio.wait({task}, timeout=CANCEL_WAIT_SECONDS)
        await self.close()
        return task is None or task.done() or task is asyncio.current_task()

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None
        grants.revoke_chat(*self.key)
        self.grant = None
        self.fingerprint = None

    # -- the loop -----------------------------------------------------------------

    async def _materialize_followups(self, batch: list) -> tuple[list[dict], Optional[list[dict]], int, list[dict]]:
        """Materialize queued follow-up rows selected for this turn into ChatItems under ``_queue_lock``.

        Flips each row to ``state='sent'`` with ``source_item_id`` set before the lock is released,
        so concurrent edits/deletes/reorders/restarts immediately observe 409 Conflict.
        """
        from database import Chat, RuntimeInput

        followup_rows = [r for r in batch if inputs.is_queued_followup(r)]
        if not followup_rows:
            return [], None, 0, []

        created_items: list[dict] = []
        auto_names: list[dict] = []
        queue_items: Optional[list[dict]] = None
        async with _db(self.profile_id).async_session_maker() as session:
            chat = await session.get(Chat, self.chat_id)
            if chat is None or chat.deleted_at is not None:
                await inputs.mark(session, [r.id for r in followup_rows], "dropped")
                batch[:] = [r for r in batch if r not in followup_rows]
                return [], None, 0, []
            next_gen = self.generation + 1
            for row in list(followup_rows):
                db_row = await session.get(RuntimeInput, row.id)
                if db_row is None or not inputs.is_editable_followup(db_row):
                    batch.remove(row)
                    continue
                data = inputs.payload(db_row)
                item = await self._materialize_user_item(session, chat, data, queued_input_id=db_row.input_uid)
                db_row.source_item_id = item.id
                db_row.state = "sent"
                db_row.generation = next_gen
                row.source_item_id = item.id
                row.state = "sent"
                row.generation = next_gen
                await session.flush()
                created_items.append(item.to_dict())
                info = await self._collect_auto_name_task(session, chat, data)
                if info:
                    auto_names.append(info)
            await session.commit()
            queue_items = await inputs.queue_snapshot(session, self.chat_id)
            queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
        return created_items, queue_items, queue_version, auto_names

    async def _run(self) -> None:
        from core.profile_context import ProfileScope

        with ProfileScope(self.profile_id):
            while True:
                self.wake.clear()
                created_items: list[dict] = []
                queue_items: Optional[list[dict]] = None
                queue_version = 0
                auto_names: list[dict] = []
                try:
                    # Reading the queue, materializing follow-ups, and starting the turn are one step
                    # under the queue lock: a Stop or edit sees either this turn or the still-queued rows.
                    async with self._queue_lock:
                        if self.ended:
                            return
                        batch = await self._next_batch()
                        if self.ended:
                            return  # forgotten while the queue was read: no further turn
                        if batch:
                            created_items, queue_items, queue_version, auto_names = (
                                await self._materialize_followups(batch)
                            )
                        turn = self._begin(batch) if batch else None
                except Exception:
                    log.exception("actor couldn't read its inputs", chat=self.chat_id)
                    return
                for item_dict in created_items:
                    await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": item_dict})
                if queue_items is not None:
                    await _ws().broadcast("chat_queue_updated", {
                        "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
                    })
                for info in auto_names:
                    self._spawn_auto_name(info)
                if not batch:
                    if self.wake.is_set():
                        # signal() came while the queue was being read, and saw this
                        # task still running: read again rather than miss its input.
                        continue
                    # No await between this check and the return, so a later
                    # signal() sees the task done and starts a new one.
                    self._schedule_idle_close()
                    return
                if self._idle_close is not None:
                    self._idle_close.cancel()
                    self._idle_close = None
                try:
                    await self._turn(batch)
                except Exception as exc:  # noqa: BLE001 - one failed turn never kills the actor
                    log.exception("runtime turn failed", chat=self.chat_id)
                    who = "Claude" if turn is not None and turn.driver == "claude" else "The model"
                    await self._failed(turn, errors.TurnError("harness_error", f"{who} stopped with an error. "
                                                              "Try again.", raw=f"{type(exc).__name__}: {exc}"))
                finally:
                    self.turn = None
                    self.turn_done.set()
                if _shutting_down:
                    return  # the turn's mark stays open: the next start picks it up
                self._after_outcome(turn)
                if self._retry is None:
                    # Ended on its own (done, paused on the user, stopped, or failed past its retries).
                    await self._close_mark()
                if turn is not None and turn.delegated:
                    try:
                        await chat_tasks.turn_over(self, turn)
                    except Exception:
                        log.exception("couldn't report child chat result", chat=self.chat_id)
                if self.scope_kind is not None and turn is not None:
                    from . import scoped
                    try:
                        await scoped.turn_over(self, turn)
                    except Exception:  # noqa: BLE001 - the owner's bookkeeping never kills the actor
                        log.exception("a scoped chat's turn couldn't be reported", chat=self.chat_id)

    async def _open_mark(self) -> None:
        from . import resume
        try:
            async with _db(self.profile_id).async_session_maker() as session:
                await resume.open_mark(session, self.chat_id)
        except Exception:  # noqa: BLE001 - a missing mark only costs the resume after a restart
            log.exception("couldn't mark the turn as under way", chat=self.chat_id)

    async def _close_mark(self) -> None:
        from . import resume
        try:
            async with _db(self.profile_id).async_session_maker() as session:
                await resume.close_mark(session, self.chat_id)
        except Exception:  # noqa: BLE001 - an open mark only means one extra resume after a restart
            log.exception("couldn't mark the turn as over", chat=self.chat_id)

    def _schedule_idle_close(self) -> None:
        if self.session is None:
            return
        if self._idle_close is not None:
            self._idle_close.cancel()
        self._idle_close = asyncio.get_running_loop().call_later(
            IDLE_CLOSE_SECONDS, lambda: asyncio.create_task(self._close_if_idle()))

    async def _close_if_idle(self) -> None:
        if self.turn is None:
            await self.close()

    async def _next_batch(self) -> list:
        if self._restarting or _shutting_down:
            return []
        async with _db(self.profile_id).async_session_maker() as session:
            fresh = await inputs.queued(session, self.chat_id)
            if not fresh:
                return []
            held = await inputs.held(session, self.chat_id)
            # Held unmaterialized follow-ups stay paused in the queue rather than merging into a new user turn.
            held_turn = [i for i in held if not inputs.is_queued_followup(i)]
            followups = [i for i in fresh if inputs.is_queued_followup(i)]
            non_followups = [i for i in fresh if not inputs.is_queued_followup(i)]
            pause = await admission.open_pause(session, self.chat_id)
            answers_ = [i for i in non_followups if i.kind == "answer"]
            users = [i for i in non_followups if i.kind in ("user", "steer", "owner")]
            continuations = [i for i in non_followups if i.kind == "continuation"]
            # A timer is the agent's own plan to keep going: a failure's hold doesn't silence it (a Stop
            # ends the chat's timers, and one firing after a Stop in this process still waits).
            wakes = [] if self.stopped else [i for i in non_followups if i.kind == "wake"]
            if pause is not None:
                if answers_:
                    self.stopped = False
                    return answers_[:1] + [i for i in non_followups if i.kind in ("notification", "wake")]
                if users:
                    await self._resolve_pauses(session, approved=False, interrupted=True)
                    self.stopped = False
                    return _owner_apart(_in_order(held_turn + non_followups))
                return []
            if held_turn or self.stopped:
                # A Stop or a failed start holds inputs until the next message, answer or retry.
                if not users and not answers_ and not continuations and not wakes:
                    return []
                self.stopped = False
                return _owner_apart(_in_order(held_turn + non_followups))
            if non_followups:
                return _owner_apart(non_followups)
            if followups:
                # Drain one queued follow-up per turn (FIFO), leaving later ones editable/reorderable.
                chosen = followups[0]
                if chosen.input_uid == self._reserved_uid:
                    return []
                return [chosen]
            return []

    def _begin(self, batch: list) -> TurnState:
        """The turn exists (and admission opens for it) before anyone hears it started.

        Called under the queue lock, so a Stop from here on finds it, cancels
        its start and keeps its prompt back.
        """
        if any(r.kind in ("user", "steer", "followup", "answer", "continuation", "owner") and r.id not in self._retried
               for r in batch):
            # The user's own message (or retry) starts afresh: its error shows, the backoff restarts.
            self._failures = 0
            self._cancel_retry()
        self._retried = set()
        self.generation += 1
        source_item_id = next((r.source_item_id for r in batch if isinstance(getattr(r, "source_item_id", None), int)), None)
        self.turn = TurnState(generation=self.generation, uid=str(uuid.uuid4()), input_ids=[r.id for r in batch],
                              projection=Projection(self.chat_id, _ws()), source_item_id=source_item_id)
        self.turn_done.clear()
        admission.reopen(self.key)
        return self.turn

    async def _hold(self, session, batch: list) -> None:
        """The batch waits for the next user message, answer or retry."""
        await inputs.hold(session, self.chat_id, [r.id for r in batch])
        await session.commit()

    async def _failed(self, turn: Optional[TurnState], error: errors.TurnError, *, retake: bool = False) -> None:
        """The harness failed this turn: its inputs are held (retried on a backoff) and the error shown once.

        ``retake``: the turn did nothing with its inputs, so even those the
        harness took in go out again.
        """
        if turn is not None:
            turn.failed = True
            turn.error = error
        if _shutting_down:
            return  # cut off by the shutdown, not failed: the next start picks it up
        async with _db(self.profile_id).async_session_maker() as session:
            if turn is not None:
                await inputs.hold(session, self.chat_id, [*turn.input_ids, *turn.sent_steers.values()],
                                  retake=retake)
                await session.commit()
            if self._failures == 0:
                await errors.write(session, _ws(), self.chat_id, error,
                                   source_item_id=turn.source_item_id if turn is not None else None)
        await _ws().broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})

    def _after_outcome(self, turn: Optional[TurnState]) -> None:
        if turn is None or turn.stopped:
            return
        if not turn.failed or self.scope_kind is not None:
            # A scoped chat's owner decides whether to try again: nothing retries on its own.
            self._failures = 0
            return
        self._failures += 1
        if self._failures > len(RETRY_BACKOFF_SECONDS):
            return  # held until the next message
        ids = [*turn.input_ids, *turn.sent_steers.values()]
        self._cancel_retry()
        seq = self._retry_seq
        self._retry = asyncio.get_running_loop().call_later(
            RETRY_BACKOFF_SECONDS[self._failures - 1], lambda: asyncio.create_task(self._retry_held(ids, seq)))

    async def _retry_held(self, ids: list[int], seq: int) -> None:
        try:
            async with self._queue_lock:
                if self.stopped or self.ended or self._restarting or seq != self._retry_seq:
                    return
                async with _db(self.profile_id).async_session_maker() as session:
                    released = await inputs.release(session, ids)
                self._retried = set(ids)
            if released:
                self.signal()
        finally:
            # Pending until the retried turn's task exists.
            if seq == self._retry_seq:
                self._retry = None

    def _cancel_retry(self) -> None:
        self._retry_seq += 1
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None

    async def _render(self, session, rows: list, *, include_artifact_context: bool = False) -> str:
        from agent.v2.conversation import _item_to_message
        from database import ChatItem

        parts = []
        for row in rows:
            data = inputs.payload(row)
            if row.kind in ("user", "steer", "followup", "owner"):
                if include_artifact_context and data.get("artifact_context"):
                    from agent.v2.system_reminders import build_artifact_context_reminder
                    reminder = await build_artifact_context_reminder(session, data["artifact_context"])
                    if reminder:
                        parts.append(reminder)
                item = await session.get(ChatItem, row.source_item_id) if row.source_item_id else None
                if item is None:
                    item = ChatItem(chat_id=self.chat_id, item_type="user_message",
                                    message_text=data.get("message_text") or "",
                                    item_metadata=json.dumps({**(data.get("item_metadata") or {}),
                                                              **({"workspace_files": data["workspace_files"]}
                                                                 if data.get("workspace_files") else {})}))
                message = _item_to_message(item)
                parts.append(str(message.get("content") if message else item.message_text or ""))
            elif row.kind == "answer":
                if data.get("job_id") and self.grant is not None:
                    # Stimma's own loop replays the chat's items, the call's result among them.
                    in_history = self.turn is not None and bool(self.turn.driver) \
                        and self.turn.driver not in HARNESS_KINDS
                    parts.append(await answers.run_approved(self.grant, row, in_history=in_history))
                    if self.turn is not None:
                        # Delivered once the harness takes in the turn that carries it.
                        self.turn.told.append(data["job_id"])
                else:
                    parts.append(data.get("text") or "")
            elif row.kind in ("notification", "wake"):
                parts.append(data.get("text") or "")
            elif row.kind == "continuation":
                parts.append(data.get("text") or "Continue from where you left off.")
        return "\n\n".join(p for p in parts if p)

    # -- one turn -------------------------------------------------------------------

    async def _turn(self, batch: list) -> None:
        from database import Chat

        ws = _ws()
        turn = self.turn or self._begin(batch)
        await ws.broadcast("agent_started", {"chat_id": self.chat_id})
        async with _db(self.profile_id).async_session_maker() as session:
            chat = await session.get(Chat, self.chat_id)
            if chat is None or chat.deleted_at is not None:
                await inputs.mark(session, [r.id for r in batch], "dropped")
                return
            route = await chat_route(session, chat)
            if route is not None:
                turn.driver = route.kind
            if route is None:
                await inputs.mark(session, [r.id for r in batch], "dropped")
                await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "completed"})
                return
            if chat.parent_chat_id:
                turn.delegated = True
                if not await chat_tasks.started(session, chat, route):
                    await inputs.mark(session, [r.id for r in batch], "dropped")
                    error = errors.TurnError("model_unavailable", "The requested agent model is unavailable. "
                                             "Choose another model in the child chat.")
                    turn.error = error
                    await errors.write(session, ws, self.chat_id, error, source_item_id=turn.source_item_id)
                    await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})
                    return
            if chat.scope_kind is None:
                async with self._queue_lock:
                    # Under Stop's lock: a Stop either came first (this turn never opens the mark and
                    # never clears the Stop) or comes after, recording itself on the open mark.
                    if turn.stopped:
                        return
                    await self._open_mark()
            owner_seed = None
            if chat.scope_kind is not None:
                from sqlalchemy import func, select

                from database import ChatItem

                from . import scoped
                self.scope_kind = chat.scope_kind
                turn.item_floor = int(await session.scalar(select(func.coalesce(func.max(ChatItem.id), 0))
                                                           .where(ChatItem.chat_id == self.chat_id)) or 0)
                why = scoped.blocked(self.profile_id, chat)
                if why is not None:
                    # A scoped chat whose tools run in a screen that isn't open: no turn.
                    turn.blocked = why
                    await inputs.mark(session, [r.id for r in batch], "dropped")
                    await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": why,
                                                         "error_code": "no_owner"})
                    return
                owner_seed = await scoped.before_session(self, session, chat, route, batch)
            first_source = min((r.source_item_id for r in batch if r.source_item_id), default=None)
            prior = await seeding.history(session, self.chat_id, before_id=first_source)
            self.turn_history = seeding.snapshot(await seeding.history(session, self.chat_id))
            if turn.stopped:
                return
            self._starting = asyncio.create_task(self._ensure_session(session, chat, route, prior))
            try:
                seed_needed = await self._starting
            except asyncio.CancelledError:
                if not turn.stopped or (asyncio.current_task() and asyncio.current_task().cancelling()):
                    raise
                return  # Stop canceled the start; Stop writes its own marker and agent_stopped
            except ToolsNotConnected as exc:
                if shutting_down():
                    return  # going down: the next start picks the turn up
                await self._hold(session, batch)
                await self._end_with_error(errors.tools_not_connected(str(exc)), session=session)
                await self.close()
                return
            except _NotReady as exc:
                if shutting_down():
                    return
                await self._hold(session, batch)
                await self._end_with_error(exc.error, session=session)
                return
            finally:
                self._starting = None
            if turn.stopped:
                return await self._unsent()
            text = await self._compose(session, chat, route, batch, prior if seed_needed else None,
                                       owner_seed=owner_seed)
            if turn.stopped:
                return await self._unsent()
            await inputs.mark(session, [r.id for r in batch], "sent", generation=self.generation)
            for row in batch:
                if row.kind == "steer":
                    turn.sent_steers[row.input_uid] = row.id
        if turn.stopped:
            # Stopped while the inputs were marked: they go back, held, unsent.
            async with _db(self.profile_id).async_session_maker() as session:
                await inputs.mark(session, turn.input_ids, "held")
            return await self._unsent()
        try:
            turn.sent = True
            await self.session.send(ev.TurnInput(uid=turn.uid, text=text, opens_turn=True))
            await self._flush_pending_steers(turn)
            await self._consume()
        except TurnStalled as exc:
            # The watchdog: nothing from the harness and nothing running. The session
            # is closed (a hung process is no use) and the inputs wait on the backoff;
            # a turn that did nothing at all is retaken whole. What the session left
            # behind (its id, its transcript files) is recorded before it closes, so
            # deleting the chat removes it even when this was the chat's first turn;
            # the next turn never resumes it.
            async with _db(self.profile_id).async_session_maker() as session:
                await self._save_session(session, revision=False)
            await self.close()
            await self._start_afresh(turn.driver)
            await self._failed(turn, errors.stalled(_who(turn.driver), exc.seconds), retake=not exc.worked)
        except (SessionLost, ToolsNotConnected) as exc:
            await self.close()
            # A harness that refused the turn says why (its card); otherwise it's lost or never got the tools.
            harness = "Antigravity" if turn.driver == "antigravity" else "Claude"
            await self._failed(turn, getattr(exc, "error", None) or (
                errors.tools_not_connected(str(exc)) if isinstance(exc, ToolsNotConnected)
                else errors.TurnError("harness_error", f"{harness} stopped unexpectedly. Try again.", raw=str(exc))))
        finally:
            await self._after_turn()

    async def _ensure_session(self, session, chat, route: Route, prior: list) -> bool:
        """Attach a harness session for this turn. True when it must be seeded."""
        if route.kind == "antigravity":
            from .drivers.acp import attach as attach_acp
            return await attach_acp(self, session, chat, route, prior)
        if route.kind != "claude":
            from .drivers.pydantic_ai import attach
            return await attach(self, session, chat, route)
        from ai_connections.claude import provider as claude
        from ai_connections import claude_launch
        from config import get_settings

        from .mcp.tools import chat_tool_names
        from .tool_calls import execution_workspace_dir, tool_scope

        located = await claude.locate()
        if located is None:
            raise _NotReady(errors.not_installed())
        settings = get_settings()
        provider = next((p for p in settings.llm_providers if p.id == route.provider_id), None)
        declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
        config = sessions.config_dir(claude_launch.environment(declared))
        account = _sign_in(claude, located, declared)
        # A saved session resumes only under the sign-in it ran as; an unknown one never matches.
        bind = sessions.binding(self.profile_id, route.provider_id,
                                f"{config}|{account or 'unknown-' + uuid.uuid4().hex}")
        revision = seeding.revision(prior)
        row = await sessions.current(session, self.chat_id)
        workspace = str(execution_workspace_dir(chat))
        fingerprint = sessions.fingerprint(binding=bind, program=str(located.path),
                                           declared=declared, model=route.model_id, effort=route.effort)

        # Reused only when Stimma knows the process runs as the same sign-in now:
        # an unknown one on either side may be another account.
        warm = (self.session is not None and self.session.client is not None and not self.tools_lost
                and grants.is_live(self.grant) and row is not None and row.id == self.session_row_id and row.binding == bind
                and row.transcript_revision == revision and self.route == route
                and self.fingerprint == fingerprint and account is not None and account == self.account)
        if warm:
            await self.session.turn_check()
            return False

        await self.close()
        from . import forks, scoped
        from .delegation import CLAUDE_CHAT_HIDDEN, claude_subagents

        why = sessions.needs_fresh(row, bind=bind, revision=revision)
        resume = row.vendor_session_id if why is None else None
        materialized_files: list[str] = []
        forked_session_id: Optional[str] = None
        if resume is None and row is None:
            pending_row = await forks.pending(session, self.chat_id, driver="claude")
            if pending_row is not None:
                source_rev = await forks.current_source_revision(session, pending_row)
                decision = forks.decide_pending(
                    pending_row, driver="claude", bind=bind, revision=revision,
                    profile_id=self.profile_id, source_current_revision=source_rev,
                )
                if decision.mode == "native_fork" and decision.source_session_id:
                    try:
                        forked_session_id, materialized_files = forks.materialize_claude_fork(
                            config_dir=config,
                            source_session_id=decision.source_session_id,
                            source_cwd=decision.source_cwd or workspace,
                            target_cwd=workspace,
                            up_to_message_id=decision.up_to_message_id,
                            source_transcript_path=decision.source_transcript_path,
                            title=chat.name or None,
                        )
                        resume = forked_session_id
                    except Exception as exc:  # noqa: BLE001 - fall back cleanly to portable seeding
                        log.info("couldn't materialize claude fork; seeding instead",
                                 chat=self.chat_id, error=type(exc).__name__)
        scope = tool_scope(chat)  # a flow chat gets the flow tools; a scoped chat its kind's
        kind = scoped.kind_of(chat)
        # Claude Code's own subagents take the place of delegate (a scoped chat has neither).
        hidden = (CLAUDE_CHAT_HIDDEN if kind is None else frozenset()) | chat_tasks.hidden(chat)
        token, grant = grants.issue_chat(profile_id=self.profile_id, chat_id=self.chat_id, workspace_dir=workspace,
                                         tool_scope=scope, generation=self.generation, model_slug=route.model_slug,
                                         hidden=hidden)
        from core.listener import port
        from .prompts import base_prompt, chat_instructions

        prompt = await base_prompt(session, chat)
        tool_names = chat_tool_names(scope, hidden, profile_id=self.profile_id, chat_id=self.chat_id)
        needs_mcp = kind is None or bool(tool_names)
        spec = ev.SessionSpec(
            program=str(located.path), declared_env=declared, cwd=workspace,
            system_prompt=prompt + chat_instructions(chat),
            mcp_url=f"http://127.0.0.1:{port()}/agent-mcp/" if needs_mcp else "",
            mcp_token=token if needs_mcp else "",
            tool_names=tool_names, model=route.model_id, effort=route.effort,
            thinking=kind.thinking if kind is not None else None,
            resume=resume, subagents=claude_subagents(prompt, tool_names) if kind is None else {},
            max_turns=kind.max_steps if kind is not None else None,
        )
        harness = ClaudeSession(spec)
        if kind is None:
            await _prepare_workspace(workspace, chat)
        try:
            await harness.start()
            if needs_mcp:
                from .mcp.endpoint import endpoint
                if not {"initialize", "tools/list"} <= endpoint.attached(grant.grant_id):
                    await harness.close()
                    raise ToolsNotConnected("the session never listed Stimma's tools")
        except BaseException:
            if materialized_files:
                sessions.remove_files(materialized_files)
            grants.revoke_chat(self.profile_id, self.chat_id)
            raise
        self.session, self.grant, self.route, self.tools_lost = harness, grant, route, False
        self.fingerprint, self.account = fingerprint, account
        self.context_digest = None
        await forks.expire_pending(session, self.chat_id)
        if resume is None or forked_session_id is not None:
            if row is not None:
                row.state = "stale"
            from database import RuntimeSession
            row = RuntimeSession(chat_id=self.chat_id, driver="claude", model=route.model_id, binding=bind,
                                 vendor_session_id=forked_session_id, persist=True,
                                 transcript_revision=revision, state="active")
            if materialized_files:
                sessions.add_files(row, materialized_files)
            session.add(row)
        row.token_hash = None
        row.model = route.model_id
        await session.commit()
        self.session_row_id = row.id
        return resume is None and bool(prior)

    async def _unsent(self) -> None:
        """Stopped after the session was ready, before the prompt went out.

        The seed and context block it carried never reached the harness, so
        the process goes: the next turn resumes or seeds afresh and sends the
        context block in full.
        """
        await self.close()

    async def _compose(self, session, chat, route: Route, batch: list, seed_items: Optional[list],
                       owner_seed: Optional[str] = None) -> str:
        from . import scoped

        kind = scoped.kind_of(chat)
        parts = []
        if kind is None and seed_items:
            parts.append(seeding.seed_text(seed_items))
        extra = []
        # An approved call's result goes out with its answer, not in this list.
        approvals = {inputs.payload(r).get("job_id") for r in batch if r.kind == "answer"} - {None}
        undelivered, told = await _undelivered_receipts(session, self.chat_id, exclude=approvals)
        if undelivered:
            extra.append(undelivered)
            if self.turn is not None:
                self.turn.told = told
        refused = [r for r in batch if r.kind == "answer"]
        if refused:
            listed = await _refused_note(session, self.chat_id)
            if listed:
                extra.append(listed)
        if kind is not None:
            body = "\n".join(p for p in (scoped.context_text(kind, batch), *extra) if p)
        else:
            artifact = next((inputs.payload(r).get("artifact_context") for r in batch
                             if inputs.payload(r).get("artifact_context")), None)
            from .tool_calls import execution_workspace_dir
            body = await context_block.body(session, chat, str(execution_workspace_dir(chat)), route.model_slug,
                                            artifact_context=artifact, extra=extra)
        digest = context_block.digest(body)
        if digest != self.context_digest and (body or kind is None):
            self.context_version += 1
            parts.append(context_block.wrap(body, self.context_version))
            self.context_digest = digest
        if kind is not None and (owner_seed or seed_items):
            # Never the conversation: a new session gets the owner's state (above) and one short line.
            parts.append(owner_seed or kind.seed)
        parts.append(await self._render(session, batch))
        return "\n\n".join(p for p in parts if p)

    async def _consume(self) -> None:
        """Project the harness's events until the turn is over.

        The turn is over at a result once no steer is outstanding. A steer
        echoed but not in any result's ``taken_in`` yet opens a turn of its
        own, so reading goes on until each one's result is in. A steer sent
        but not echoed gets :data:`STEER_GRACE_SECONDS` after the result for
        its echo; so does an echoed one when the harness doesn't say what a
        result took in. Anything the harness does for a turn (an echo of ours,
        text, a tool call) ends the grace: it's working.
        """
        turn = self.turn
        assert turn is not None and self.session is not None
        async with _db(self.profile_id).async_session_maker() as session:
            await self._read_events(session, turn, self.session.events())

    async def _next_event(self, turn: TurnState, events, state: dict, grace_until: Optional[float]):
        """The harness's next event, or None once a steer's grace ran out.

        Watchdog: while the harness sends nothing and none of the chat's calls
        runs (a running call has its own limits, a card waits for the user),
        the turn gets :data:`SILENT_TURN_SECONDS`; then it is ended
        (:class:`TurnStalled`). The pending read survives each look, so the
        harness's stream is never cut mid-event.
        """
        loop = asyncio.get_running_loop()
        while True:
            if state["pending"] is None:
                state["pending"] = asyncio.ensure_future(events.__anext__())
            now = loop.time()
            if grace_until is not None:
                timeout = max(0.0, grace_until - now)
            else:
                timeout = max(0.0, min(WATCH_SECONDS, state["seen"] + SILENT_TURN_SECONDS - now))
            done, _ = await asyncio.wait({state["pending"]}, timeout=timeout)
            if done:
                future, state["pending"] = state["pending"], None
                try:
                    event = future.result()
                except StopAsyncIteration:
                    if grace_until is not None:
                        return None
                    raise SessionLost("Claude Code ended")
                state["seen"] = loop.time()
                return event
            now = loop.time()
            if grace_until is not None:
                if now >= grace_until:
                    return None  # no echo in time: the steer goes out again with the next turn
                continue
            if ledger.running_for_chat(self.key) or admission.gate(self.key).asking:
                # A call of the chat is running, or a delegated task's call waits on its card: activity.
                state["seen"] = now
                continue
            if now - state["seen"] >= SILENT_TURN_SECONDS:
                log.warning("runtime turn stalled", chat=self.chat_id, driver=turn.driver)
                raise TurnStalled(now - state["seen"], worked=state["worked"])

    async def _read_events(self, session, turn: TurnState, events) -> None:
        loop = asyncio.get_running_loop()
        grace_until: Optional[float] = None
        state: dict = {"pending": None, "seen": loop.time(), "worked": False}
        try:
            while True:
                event = await self._next_event(turn, events, state, grace_until)
                if event is None:
                    break
                if isinstance(event, (ev.Text, ev.Reasoning, ev.ToolUse, ev.ToolResultCommitted)):
                    state["worked"] = True
                if isinstance(event, (ev.Text, ev.Reasoning, ev.ToolUse, ev.ToolResultCommitted)) or (
                        isinstance(event, ev.Accepted) and (event.uid == turn.uid or event.uid in turn.sent_steers)):
                    grace_until = None
                if isinstance(event, ev.Accepted):
                    await self._accepted(session, turn, event.uid)
                elif isinstance(event, ev.Text):
                    await turn.projection.text(session, event.text, anchor=event.anchor,
                                               session_id=self.session.session_id, user_uid=turn.uid,
                                               source_item_id=turn.source_item_id)
                elif isinstance(event, ev.Reasoning):
                    await turn.projection.reasoning(session, event.text)
                elif isinstance(event, ev.ToolResultCommitted):
                    if event.tool_use_id in turn.paused or any(dispatch.unnamed_call(p) for p in turn.paused):
                        # The pause's result is in: interrupt first, before the harness
                        # asks the model for more. A harness that doesn't name its calls
                        # to Stimma (agy) reports them under ids of its own, so a pause it
                        # can't name is in at the first result committed after it.
                        await self.session.interrupt()
                    if self.grant is not None:
                        await dispatch.confirm_delivered(self.grant, event.tool_use_id, event.text)
                elif isinstance(event, ev.Compacting):
                    await turn.projection.compacting(session)
                elif isinstance(event, ev.Compacted):
                    if event.trigger != "trimmed" and event.failed is None:
                        # The summary may have dropped Stimma's context block: send it again.
                        self.context_digest = None
                    await turn.projection.compacted(session, event, stopped=turn.stopped)
                elif isinstance(event, ev.RateLimit):
                    turn.projection.usage.window(event.kind, event.utilization)
                    if event.status == "rejected":
                        turn.limit_hit = True
                        turn.rate_limited = event.resets_at
                elif isinstance(event, ev.TurnEnded):
                    model = next(iter(event.model_usage or {}), "") if event.model_usage else ""
                    turn.projection.usage.add(event.usage, event.duration_ms, model)
                    if event.is_error and not turn.stopped and not turn.paused and event.subtype != "error_during_execution":
                        turn.projection.error = event.error or errors.from_turn(
                            event.result, event.api_error_status, event.subtype, turn.rate_limited, turn.limit_hit)
                    elif not event.is_error and not state["worked"] and not turn.stopped and not turn.paused:
                        # The model ended the turn having said and done nothing: say so, never just go quiet.
                        turn.projection.error = errors.empty_reply()
                    if event.taken_in is not None:
                        # The result lists what the turn took in. Claude Code doesn't always echo
                        # a prompt it took (a <task-notification> prompt never comes back), and an
                        # input left unconsumed would go out again, turn after turn.
                        for uid in event.taken_in:
                            if uid == turn.uid or uid in turn.sent_steers:
                                await self._accepted(session, turn, uid)
                        turn.awaiting.difference_update(event.taken_in)
                    if turn.stopped or turn.paused:
                        break
                    if turn.awaiting and event.taken_in is not None:
                        continue  # each echoed steer not taken in yet opens a turn of its own: read on
                    if turn.awaiting or set(turn.sent_steers) - turn.accepted_steers:
                        # Sent but not yet echoed (or the harness didn't say what it took
                        # in): give it a moment, reading whatever comes meanwhile.
                        grace_until = loop.time() + STEER_GRACE_SECONDS
                        continue
                    break
        finally:
            if state["pending"] is not None and not state["pending"].done():
                state["pending"].cancel()

    async def _accepted(self, session, turn: TurnState, uid: str) -> None:
        """The harness echoed one of our inputs: the only evidence it was taken in."""
        from database import RuntimeInput
        from sqlalchemy import select

        if uid == turn.uid:
            if turn.accepted:
                return
            turn.accepted = True
            # Steers sent again in this prompt were taken in with it.
            turn.accepted_steers.update(u for u, i in turn.sent_steers.items() if i in turn.input_ids)
            # The turn's inputs, steers sent again with it included (their items are written now).
            rows = (await session.execute(select(RuntimeInput).where(RuntimeInput.id.in_(turn.input_ids))
                                          .order_by(RuntimeInput.id))).scalars().all()
            await turn.projection.taken_in(session, list(rows))
            # The late results this prompt carried reached the harness with it.
            for job_id in turn.told:
                await ledger.mark_delivered(session, job_id)
            return
        input_id = turn.sent_steers.get(uid)
        if input_id is None or uid in turn.accepted_steers:
            return
        turn.accepted_steers.add(uid)
        turn.awaiting.add(uid)
        row = await session.get(RuntimeInput, input_id)
        if row is not None:
            await turn.projection.taken_in(session, [row])

    async def _after_turn(self) -> None:
        turn = self.turn
        if turn is None:
            return
        # A delegated task the harness gave up on (or never saw finish) doesn't run on past its turn.
        await ledger.end_own_loops(self.key)
        if _shutting_down:
            # Nothing is settled or requeued: what was running is lost with the process, and the
            # next start tells the agent so. What the turn wrote, and its session, are kept.
            async with _db(self.profile_id).async_session_maker() as session:
                await turn.projection.finish(session)
                await self._save_session(session)
            return
        if not turn.stopped and not turn.paused:
            # Calls the harness gave up on without a cancel (Claude's idle timeout) are settled.
            # After a failed turn the retry carries their results, so nothing else is told.
            for run in ledger.running_for_chat(self.key):
                if run.tool_name not in OWN_LOOP:
                    task = asyncio.create_task(self._settle_left_running(run, notify=not turn.failed))
                    self._settling.add(task)
                    task.add_done_callback(self._settling.discard)
        ws = _ws()
        queue_items = None
        queue_version = 0
        async with _db(self.profile_id).async_session_maker() as session:
            # Sent but never echoed: back in the queue, delivered once with the next turn
            # (held after a Stop or a failure, until the next message or retry).
            requeued = await inputs.requeue_unconsumed(
                session, self.chat_id, to="held" if turn.stopped or turn.failed else "queued")
            if requeued:
                queue_items = await inputs.queue_snapshot(session, self.chat_id)
                queue_version = inputs.bump_queue_version(self.chat_id, self.profile_id)
            await turn.projection.finish(session)
            error = getattr(turn.projection, "error", None)
            if error is not None:
                await errors.write(session, ws, self.chat_id, error, source_item_id=turn.source_item_id)
            await self._save_session(session)
        if not turn.paused:
            await self._apply_chat_move(turn.driver)
        if queue_items is not None:
            await ws.broadcast("chat_queue_updated", {
                "chat_id": self.chat_id, "items": queue_items, "queue_version": queue_version,
            })
        if turn.stopped:
            return  # Stop announces its own agent_stopped, after the stop marker
        if turn.paused or turn.failed:
            return  # waiting on the user (the card is up), or the failure was announced
        if error is not None:
            await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})
        else:
            await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "completed"})
        if requeued and not self.stopped:
            self.wake.set()

    async def _apply_chat_move(self, driver: str) -> None:
        """The move into another project the agent asked for (``library`` ``move_chat``), now its turn is over.

        Not while a call of the chat still runs: it works in the chat's
        folder, so the move waits for a later turn's end. The folder moves, so
        a vendor's session (its working directory the old folder) starts
        afresh next turn, seeded from the chat.
        """
        from agent.v2.service import apply_pending_chat_move, pending_chat_move

        if pending_chat_move(self.chat_id) is None or ledger.running_for_chat(self.key):
            return
        try:
            moved = await apply_pending_chat_move(self.chat_id, _ws())
        except Exception:  # noqa: BLE001 - the turn still ends
            log.exception("couldn't move the chat into its project", chat=self.chat_id)
            return
        if moved:
            await self.close()
            await self._start_afresh(driver)

    async def _start_afresh(self, driver: str) -> None:
        """The next turn starts a new vendor session (seeded from the chat), not a resume of this one.

        Only the resume is given up: the session's id and transcript files stay
        recorded, so deleting the chat still removes them.
        """
        from .drivers.acp import DRIVER as ACP_DRIVER

        name = {"claude": "claude", "antigravity": ACP_DRIVER}.get(driver)
        if name is None:
            return  # an in-process model rebuilds its history every turn
        async with _db(self.profile_id).async_session_maker() as session:
            row = await sessions.current(session, self.chat_id, driver=name)
            if row is not None:
                row.transcript_revision = "stalled"
                await session.commit()

    async def _settle_left_running(self, run, *, notify: bool = True) -> None:
        """A call still running when its turn ended: it never stays "running" for good.

        run_code/run_file move to the background now (and report back when
        done, as always). Any other call gets :data:`ORPHAN_LIMIT_SECONDS`
        to finish; past that it is stopped, with an error receipt and card.
        Either way the chat is told once it settles, so the result reaches
        the model as a notification turn (deduped by job).
        """
        from database import Chat, ChatItem, RuntimeJob

        # Once per job: a later turn ending while it still runs leaves it to the first.
        if run.settle_claimed:
            return
        run.settle_claimed = True
        if run.tool_name in DETACHABLE and await ledger.detach(run.key, reason="long", wake=True):
            return
        try:
            await asyncio.wait_for(asyncio.shield(run.done.wait()), ORPHAN_LIMIT_SECONDS)
            stopped = False
        except asyncio.TimeoutError:
            stopped = True
        error = errors.call_stalled(run.tool_name, ORPHAN_LIMIT_SECONDS) if stopped else None
        if stopped:
            async with _db(self.profile_id).async_session_maker() as session:
                row = await session.get(RuntimeJob, run.job_id)
                if row is not None and row.receipt is None:
                    await ledger.write_receipt(session, run.job_id, Receipt.text(
                        f"Error: {error.message}", is_error=True), "failed")
                    await session.commit()
                else:
                    # It settled on its own as the limit passed: its own result stands.
                    stopped, error = False, None
            if stopped:
                run.task.cancel()
                await asyncio.wait({run.task}, timeout=CANCEL_WAIT_SECONDS)
        if self.ended or (not notify and error is None):
            return

        uid = f"job-{run.job_id}"
        async with _db(self.profile_id).async_session_maker() as session:
            row = await session.get(RuntimeJob, run.job_id)
            chat = await session.get(Chat, self.chat_id)
            if (row is None or row.deleted_at is not None or chat is None or chat.deleted_at is not None
                    or (not stopped and row.state == "cancelled")  # Stop ended it: nothing to tell
                    or await inputs.exists(session, self.chat_id, uid)):
                return
            # The card and the notification that dedupes it are one transaction.
            card = errors.add(session, self.chat_id, error) if error is not None else None
            item = None
            if notify:
                # The result itself goes with the turn (as a late result); this says why that turn runs.
                text = (f"The {run.tool_name} call {row.tool_use_id}, still running when your turn ended, has "
                        f"{'been stopped' if stopped else 'finished'}.")
                item = ChatItem(chat_id=self.chat_id, item_type="user_message", message_text=text,
                                item_metadata=json.dumps({
                                    "runtime_job": run.job_id,
                                    "background_task": {"state": "stopped" if stopped else "completed"}}))
                session.add(item)
                await session.flush()
                session.add(inputs.new(self.chat_id, "notification", uid, {"text": text}, source_item_id=item.id))
            await session.commit()
            for created in (card, item):
                if created is not None:
                    await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": created.to_dict()})
        if item is not None and not self.stopped:
            self.signal()

    async def _save_session(self, session, *, revision: bool = True) -> None:
        """Record the vendor session (its id and transcript files) and, with ``revision``, what it can resume from."""
        from database import RuntimeSession

        if self.session_row_id is None or self.session is None:
            return
        row = await session.get(RuntimeSession, self.session_row_id)
        if row is None:
            return
        if self.session.session_id:
            row.vendor_session_id = self.session.session_id
            if row.driver == "claude":
                from ai_connections import claude_launch
                config = sessions.config_dir(claude_launch.environment(self.session.spec.declared_env))
                sessions.add_files(row, sessions.transcript_files(config, self.session.spec.cwd,
                                                                  self.session.session_id))
        if revision:
            # From the turn's start: an item deleted or edited during the turn makes the next turn start afresh.
            row.transcript_revision = seeding.revision_after_turn(self.turn_history,
                                                                  await seeding.history(session, self.chat_id))
        await session.commit()

    async def _end_with_error(self, error: errors.TurnError, session=None) -> None:
        ws = _ws()
        source_item_id = None
        if self.turn is not None:
            self.turn.error = error
            source_item_id = self.turn.source_item_id
        if session is None:
            async with _db(self.profile_id).async_session_maker() as fresh:
                await errors.write(fresh, ws, self.chat_id, error, source_item_id=source_item_id)
        else:
            await errors.write(session, ws, self.chat_id, error, source_item_id=source_item_id)
        await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})

    async def _resolve_pauses(self, session, *, approved: bool, interrupted: bool) -> None:
        from database import ChatItem, RuntimePause
        from sqlalchemy import select

        open_rows = (await session.execute(select(RuntimePause).where(
            RuntimePause.chat_id == self.chat_id, RuntimePause.state == "open"))).scalars().all()
        created = []
        for pause in open_rows:
            pause.resolve()
            request = await admission.pause_card_id(session, self.chat_id, pause.tool_use_id)
            meta = ({"answer": "", "interrupted": True} if pause.kind == "ask_user"
                    else {"approved": approved, "scope": "once"})
            if request is not None:
                meta["request_item_id"] = request
            item = ChatItem(chat_id=self.chat_id, item_type="hitl_response", item_metadata=json.dumps(meta))
            session.add(item)
            created.append(item)
        await session.commit()
        for item in created:
            await _ws().broadcast("chat_item_created", {"chat_id": self.chat_id, "item": item.to_dict()})


class TurnStalled(Exception):
    """The watchdog ended a turn: the harness sent nothing for too long while nothing of the chat ran."""

    def __init__(self, seconds: float, *, worked: bool = False) -> None:
        super().__init__(f"no activity for {int(seconds)} s")
        self.seconds = seconds
        self.worked = worked  # the turn had replied or called tools before it went silent


def _who(driver: str) -> str:
    return {"claude": "Claude", "antigravity": "Antigravity"}.get(driver, "The model")


class _NotReady(Exception):
    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.message)
        self.error = error


def _sign_in(connection, located, declared: dict) -> Optional[str]:
    """Who a process started now runs as; None when Stimma can't tell.

    A launch that declares its own key runs as that key, which the session
    fingerprint covers. Otherwise it runs on the connection's sign-in, as the
    connection last reported it. Never asked here (that would run the program
    on the plan's sign-in from a chat turn); the connection forgets its answer
    whenever a sign-in starts or ends, so a reconnect is unknown until the
    connection reads it again, and unknown is never reused.
    """
    if any(declared.get(name) for name in OWN_KEY_VARIABLES):
        return "own key"
    return _known_account(connection, located)


def _known_account(connection, located) -> Optional[str]:
    """The sign-in the connection last reported for this program, if it has one cached (never asks)."""
    cached = getattr(connection, "_status_cache", None)
    try:
        if cached and cached[1][0] == str(located.path):
            return getattr(cached[2], "account", None) or None
    except (IndexError, TypeError):
        pass
    return None


def _in_order(rows: list) -> list:
    return sorted({r.id: r for r in rows}.values(), key=inputs.sort_key)


def _owner_apart(rows: list) -> list:
    """Owner work (a scoped chat's caller) is a turn of its own, after whatever was queued before it."""
    for index, row in enumerate(rows):
        if row.kind == "owner":
            return rows[:index] if index else rows[:1]
    return rows


async def _prepare_workspace(workspace: str, chat) -> None:
    try:
        from agent.v2.tool_fs import materialize_tool_fs_with_lora_notes
        from providers.registry import ProviderRegistry
        await materialize_tool_fs_with_lora_notes(ProviderRegistry.get_instance(), workspace,
                                                  sdk_help=chat.flow_id is None)
    except Exception as exc:  # noqa: BLE001
        log.warning("couldn't write the tool catalog into the workspace", error=type(exc).__name__)
    try:
        from agent.v2.tools._workspace_files import ensure_skills_mount
        ensure_skills_mount(workspace)
    except Exception as exc:  # noqa: BLE001
        log.warning("couldn't mount skills into the workspace", error=type(exc).__name__)
    try:
        from memory_store import ensure_memory_mount
        ensure_memory_mount(workspace, chat.project_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("couldn't mount memory into the workspace", error=type(exc).__name__)


async def _undelivered_receipts(session, chat_id: int, exclude=frozenset()) -> tuple[str, list[int]]:
    """Results committed after the harness gave up on the call (an interrupt), and their job ids.

    They count as delivered once the turn that carries them is taken in.
    """
    from database import RuntimeJob
    from sqlalchemy import func, select

    from .ledger import Receipt

    raw = RuntimeJob.receipt
    rows = await session.execute(select(
        RuntimeJob.id, RuntimeJob.tool_name, RuntimeJob.tool_use_id, raw,
    ).where(
        RuntimeJob.chat_id == chat_id, raw.is_not(None), RuntimeJob.deleted_at.is_(None),
        func.json_extract(func.iif(func.json_valid(raw), raw, "{}"), "$.delivered").is_distinct_from(1),
        RuntimeJob.state.in_(("done", "failed", "detached", "cancelled"))).order_by(RuntimeJob.id))
    lines, told = [], []
    for row in rows:
        receipt = Receipt.from_json(row.receipt)
        if receipt is None or receipt.delivered or row.id in exclude:
            continue
        lines.append(f"- {row.tool_name} (call {row.tool_use_id}): {receipt.summary(300)}")
        told.append(row.id)
    if not lines:
        return "", []
    return "Results of calls that finished after the turn was interrupted:\n" + "\n".join(lines), told


async def _refused_note(session, chat_id: int) -> str:
    from database import RuntimePause
    from sqlalchemy import select

    pause = (await session.execute(select(RuntimePause).where(RuntimePause.chat_id == chat_id)
                                   .order_by(RuntimePause.id.desc()).limit(1))).scalar_one_or_none()
    if pause is None:
        return ""
    refused = await admission.refused_since(session, chat_id, pause.created_at)
    if not refused:
        return ""
    calls = "; ".join(f"{r.tool_name}({r.args_json[:120]})" for r in refused)
    return f"Not run while waiting for the user: {calls}. Issue them again if they're still needed."


def current_turn(profile_id: str, chat_id: int) -> Optional[TurnState]:
    """The turn the chat's actor is running now, if any (an identity: a new turn is a new object)."""
    found = actors.existing(profile_id, chat_id)
    return found.turn if found is not None else None


class ActorRegistry:
    def __init__(self) -> None:
        self._actors: dict[tuple[str, int], ChatActor] = {}
        dispatch.on_pause(self._on_pause)
        grants.on_stale_use(self._on_stale)

    def get(self, profile_id: str, chat_id: int) -> ChatActor:
        key = (profile_id, chat_id)
        actor = self._actors.get(key)
        if actor is None:
            actor = self._actors[key] = ChatActor(profile_id, chat_id)
        return actor

    def existing(self, profile_id: str, chat_id: int) -> Optional[ChatActor]:
        return self._actors.get((profile_id, chat_id))

    def running_chat_ids(self, profile_id: str) -> list[int]:
        # A scoped chat isn't one of the user's chats: it never shows as running.
        return sorted(c for (p, c), a in self._actors.items()
                      if p == profile_id and a.running and a.scope_kind is None)

    def _on_pause(self, chat_key: tuple[str, int], tool_use_id: str) -> None:
        actor = self._actors.get(chat_key)
        if actor is not None:
            actor.pause_recorded(tool_use_id)

    def _on_stale(self, grant: ChatGrant) -> None:
        actor = self._actors.get(grant.chat_key)
        if actor is not None:
            actor.tools_lost = True

    async def forget(self, profile_id: str, chat_id: int) -> bool:
        """Drop a chat's actor for good: its turn stops, and its loop ends before this returns.

        False when the loop didn't end even canceled: the ended actor stays
        registered (it starts no turn, and no second actor starts for the
        chat) until its loop ends.
        """
        key = (profile_id, chat_id)
        actor = self._actors.get(key)
        if actor is None:
            grants.revoke_chat(profile_id, chat_id)
            admission.forget(key)
            return True
        if not await actor.end():
            actor.task.add_done_callback(lambda _task: self._drop(key, actor))
            return False
        self._drop(key, actor)
        return True

    def _drop(self, key: tuple[str, int], actor: ChatActor) -> None:
        if self._actors.get(key) is actor:
            del self._actors[key]
            admission.forget(key)

    def begin_shutdown(self) -> None:
        """From here on no turn starts, and turns cut off are left for the next start to pick up."""
        global _shutting_down
        _shutting_down = True

    async def shutdown(self) -> None:
        # The backend calls :meth:`begin_shutdown` first (at the stop signal); tests use this alone to drop
        # every actor between cases.
        # All at once: each harness may take a moment to stop its turn cleanly, and the app gives the
        # backend only a few seconds to quit.
        await asyncio.gather(*(actor.close() for actor in list(self._actors.values())), return_exceptions=True)
        self._actors.clear()


actors = ActorRegistry()


async def settle_at_startup(*, queue=None) -> list[tuple[str, int]]:
    """At startup, before the generation queue's workers run: settle what the last process left.

    A hard Stop's generations stay stopped (their queued jobs are canceled
    before any worker can dispatch them), lost jobs are settled, intents are
    reconciled and inputs sent but not taken in go back in the queue. Returns
    the chats with queued inputs.
    """
    from database_registry import get_database_registry
    from core.profile_context import ProfileScope

    from .ledger import settle_lost_jobs

    registry = get_database_registry()
    pending: list[tuple[str, int]] = []
    for profile in registry.list_profiles():
        profile_id = profile["id"]
        with ProfileScope(profile_id):
            db = registry.get_database(profile_id)
            async with db.async_session_maker() as session:
                await intents.cancel_stopped(session, profile_id, queue=queue)
            async with db.async_session_maker() as session:
                from .scoped import settle_at_startup as settle_scoped
                await settle_scoped(session)
            async with db.async_session_maker() as session:
                # Settling, telling and resuming are one commit: a crash in between never settles a
                # loss without its notice (the next start finds the jobs still running and tries again).
                try:
                    resumed = await _settle_and_resume(session, profile_id)
                except Exception:  # noqa: BLE001 - a missing notice never blocks recovery
                    await session.rollback()
                    log.exception("couldn't tell chats what a restart lost")
                    resumed = set()
                    await settle_lost_jobs(session, profile_id)
                    await intents.reconcile(session)
                _resumed_at_startup.update((profile_id, chat_id) for chat_id in resumed)
                await inputs.requeue_all_sent(session)
                await chat_tasks.settle_at_startup(session)
                pending += [(profile_id, chat_id) for chat_id in await inputs.chats_with_queued(session)]
    return pending


# Chats the last startup gave a turn to pick their work up; :func:`recover` starts them a few at a time.
_resumed_at_startup: set[tuple[str, int]] = set()


async def _settle_and_resume(session, profile_id: str) -> set[int]:
    """What the last process left, settled in this one transaction (the caller commits on success).

    Every chat that was working (its turn's mark is open, or work it started
    was lost) gets a ``<restart>`` notice and a turn to pick the work up
    (:mod:`.resume`). A chat that isn't resumed (it waits on the user, or kept
    restarting mid-turn) gets the old treatment: a card on the turn that was
    cut, and what was lost told with its next message. Returns the resumed chats.
    """
    from . import resume
    from .ledger import settle_lost_jobs

    unanswered = await _unanswered(session)  # before anything below adds to the chats
    lost = await settle_lost_jobs(session, profile_id, commit=False)
    unknown = await intents.reconcile(session, commit=False)
    told = await _lost_by_chat(session, lost, unknown)
    marks = await resume.open_marks(session)
    resumed, gave_up = await resume.choose(session, set(told))
    for chat_id, item_id in unanswered.items():
        if chat_id not in resumed:
            errors.add(session, chat_id, errors.restart_interrupted(), source_item_id=item_id)
    for chat_id in gave_up - set(unanswered):
        errors.add(session, chat_id, errors.restart_interrupted())
    for chat_id in gave_up:
        # What its last turn was sent (an earlier restart's notice among it) waits for the user's next
        # message; requeued, it would start the very turn this chat isn't given.
        await inputs.hold(session, chat_id)
    # A restart's notice that never got through is folded into this restart's own. A chat given up
    # on keeps its notice held with the rest, for the user's next message.
    earlier = await resume.drop_stale_notices(session, resumed)
    from .chats import add_notification
    for chat_id in sorted(resumed):
        entry = told.get(chat_id) or {}
        before = earlier.get(chat_id) or {}
        # What an earlier restart lost was settled then; its notice is the only record. Its generations
        # are told again as they stand now, once each.
        lost_parts = [*before.get("parts", []), *(entry.get("parts") or [])]
        job_ids = [*before.get("job_ids", []), *(entry.get("job_ids") or [])]
        unknown_now = [*(entry.get("unknown") or []), *await resume.intents_by_id(session, before.get("intent_ids", []))]
        text = await resume.notice_text(session, chat_id, cut=chat_id in marks or bool(before.get("cut")),
                                        parts=lost_parts, job_ids=job_ids, unknown=unknown_now)
        item, row = resume.add_resume(session, chat_id, text, cut=chat_id in marks or bool(before.get("cut")),
                                      parts=lost_parts, job_ids=job_ids,
                                      intent_ids=sorted({i.id for i in unknown_now}))
        await session.flush()
        row.source_item_id = item.id
        log.info("resuming a chat the restart cut off", chat=chat_id, cut=chat_id in marks,
                 lost_jobs=len(entry.get("job_ids") or []))
    for chat_id, entry in told.items():
        if chat_id in resumed:
            continue
        # The chat shows a line built from the task, never the text, which is for the model.
        item, row = add_notification(session, chat_id, {"text": _held_text(entry),
                                                        "task": entry["task"] or {"state": "interrupted"}})
        row.state = "held"
        await session.flush()
        row.source_item_id = item.id
    await session.commit()
    return resumed


async def _unanswered(session) -> dict[int, int]:
    """Turns the last process ended mid-way, by chat: the item to hang a card on.

    Found by what it left last: a message the model had taken in, or a call
    with no result (unless the chat waits on the user).
    """
    from database import ChatItem, RuntimeInput, RuntimeJob
    from sqlalchemy import func, select

    newest = (select(func.max(ChatItem.id)).where(ChatItem.chat_id == RuntimeInput.chat_id)
              .correlate(RuntimeInput).scalar_subquery())
    rows = list((await session.execute(select(RuntimeInput.chat_id, RuntimeInput.source_item_id).where(
        RuntimeInput.state == "consumed", RuntimeInput.deleted_at.is_(None),
        RuntimeInput.source_item_id.is_not(None), RuntimeInput.source_item_id == newest))).all())
    last_call = (select(func.max(ChatItem.id)).where(ChatItem.chat_id == RuntimeJob.chat_id)
                 .correlate(RuntimeJob).scalar_subquery())
    calls = (await session.execute(select(ChatItem.chat_id, ChatItem.id).join(
        RuntimeJob, (RuntimeJob.chat_id == ChatItem.chat_id) & (RuntimeJob.tool_use_id == ChatItem.tool_call_id)).where(
        ChatItem.item_type == "tool_call", ChatItem.id == last_call, RuntimeJob.deleted_at.is_(None),
        RuntimeJob.state.in_(("admitted", "running", "cancelled", "interrupted"))))).all()
    for chat_id, item_id in calls:
        if await admission.open_pause(session, chat_id) is None:
            rows.append((chat_id, item_id))
    return dict(rows)


async def _lost_by_chat(session, lost_job_ids: list[int], unknown: list) -> dict[int, dict]:
    """What a restart lost, by chat: the notice's parts, the task its line is built from, and the jobs.

    A background run's own notification will never come; a call that was
    running has no result; a generation that was running may or may not
    have finished (and been charged).
    """
    from database import RuntimeJob
    from sqlalchemy import select

    from agent.v2 import background as bg

    jobs = (await session.execute(select(RuntimeJob).where(RuntimeJob.id.in_(lost_job_ids)))).scalars().all() \
        if lost_job_ids else []
    chats: dict[int, dict] = {}
    for job in jobs:
        entry = chats.setdefault(job.chat_id, {"parts": [], "task": None, "job_ids": [], "unknown": []})
        entry["job_ids"].append(job.id)
        if job.bg_id:
            try:
                label = str((json.loads(job.args_json or "{}") or {}).get("label") or "").strip()
            except (ValueError, TypeError, AttributeError):
                label = ""
            entry["parts"].append(bg.lost_notification_text(job.bg_id, label))
            entry["task"] = entry["task"] or {"id": job.bg_id, "label": label, "state": "interrupted"}
        else:
            entry["parts"].append(
                f"<task-notification>\nThe {job.tool_name} call {job.tool_use_id or ''} was interrupted: the "
                "Stimma server restarted while it was running, and it has no result. Check what's in the chat "
                "before running it again.\n</task-notification>")
    by_chat: dict[int, list] = {}
    for intent in unknown:
        by_chat.setdefault(intent.chat_id, []).append(intent)
    for chat_id, found in by_chat.items():
        entry = chats.setdefault(chat_id, {"parts": [], "task": None, "job_ids": [], "unknown": []})
        entry["unknown"] = found
        entry["task"] = {**(entry["task"] or {"state": "interrupted"}), "generations": len(found)}
    return chats


def _held_text(entry: dict) -> str:
    parts = list(entry["parts"])
    if entry.get("unknown"):
        parts.append(f"<task-notification>\n{intents.describe_unknown(entry['unknown'])}\n</task-notification>")
    return "\n".join(parts)


async def _tell_lost(session, lost_job_ids: list[int], unknown: list) -> None:
    """What a restart lost, told once to each chat with its next message (held: it starts no turn)."""
    from .chats import add_notification

    chats = await _lost_by_chat(session, lost_job_ids, unknown)
    for chat_id, entry in chats.items():
        # The chat shows a line built from the task, never the text, which is for the model.
        task = entry["task"] or {"state": "interrupted"}
        item, row = add_notification(session, chat_id, {"text": _held_text(entry), "task": task})
        row.state = "held"
        await session.flush()
        row.source_item_id = item.id
    await session.commit()


async def sweep_after_startup() -> None:
    """Antigravity's leftovers (conversations of deleted chats whose removal didn't finish, and of
    small-call threads an earlier run never ended).

    Run as a background task once the backend serves; startup never waits
    for it (each removal runs agy, a few at a time, with a short timeout).
    """
    from database_registry import get_database_registry
    from core.profile_context import ProfileScope

    from . import small_calls
    from .drivers.acp import sweep as sweep_agy

    try:
        await small_calls.sweep_threads()
    except Exception:  # noqa: BLE001 - tried again next start
        log.warning("removing leftover Antigravity threads failed", exc_info=True)
    for profile in get_database_registry().list_profiles():
        with ProfileScope(profile["id"]):
            await sweep_agy(profile["id"])


async def recover(*, serving=None, pending: Optional[list[tuple[str, int]]] = None) -> None:
    """At startup: settle (unless :func:`settle_at_startup` already did), then pick up queued inputs.

    The actors start only once Stimma's tools are reachable (``serving``,
    by default the MCP endpoint and the backend's listener both answering):
    a harness started earlier can't attach its tools, and its turn would
    fail. Until then recovery keeps waiting; it never starts them anyway.
    """
    if pending is None:
        pending = await settle_at_startup()
    if not pending:
        return
    if serving is None:
        from .mcp.endpoint import endpoint
        serving = endpoint.wait_until_serving
    while not await serving():
        log.warning("Stimma's tools aren't reachable yet; queued chats wait for them")
        await asyncio.sleep(SERVING_RETRY_SECONDS)
    from .resume import RESUME_AT_ONCE, RESUME_STAGGER_SECONDS
    resumed = [key for key in pending if key in _resumed_at_startup]
    for profile_id, chat_id in pending:
        if (profile_id, chat_id) not in _resumed_at_startup:
            actors.get(profile_id, chat_id).signal()
    # The chats picked up after the restart start a few at a time, not every harness at once.
    for index, (profile_id, chat_id) in enumerate(resumed):
        if index and index % RESUME_AT_ONCE == 0:
            await asyncio.sleep(RESUME_STAGGER_SECONDS)
        _resumed_at_startup.discard((profile_id, chat_id))
        actors.get(profile_id, chat_id).signal()
