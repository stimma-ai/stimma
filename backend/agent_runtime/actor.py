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
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from core.logging import get_logger

from . import admission, answers, context_block, dispatch, errors, inputs, intents, seeding, sessions
from .drivers import base as ev
from .drivers.claude import ClaudeSession, SessionLost, ToolsNotConnected
from .ledger import DETACHABLE, OWN_LOOP, Receipt, ledger
from .mcp.grants import ChatGrant, grants
from .projection import Projection
from .routing import Route, chat_route

log = get_logger(__name__)

PAUSE_COMMIT_FALLBACK_SECONDS = 2.0
STEER_GRACE_SECONDS = 3.0
IDLE_CLOSE_SECONDS = 600.0
# A failed turn's inputs are retried after these delays, then wait for the next message.
RETRY_BACKOFF_SECONDS = (5.0, 30.0, 120.0)
# Watchdog: a turn whose harness sends nothing for this long while none of the chat's calls
# runs is ended (typed error card, inputs held on the backoff above). Long enough for the
# slowest whole reply a model sends without streaming.
SILENT_TURN_SECONDS = 900.0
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
# A launch that declares one of these runs on its own key, not on the connection's sign-in.
OWN_KEY_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
STOP_MARKER_TEXT = "The user interrupted the current operation."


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
        # Held by the loop while it reads the queue and starts a turn, and by Stop:
        # a Stop either finds the turn or holds the inputs before the loop reads them.
        self._queue_lock = asyncio.Lock()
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
        if self.ended:
            return
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name=f"chat-actor-{self.chat_id}")

    async def steer(self, steer_id: str, payload: dict) -> bool:
        """Deliver a message into the running turn. False when no turn runs (or it was stopped)."""
        turn = self.turn
        if turn is None or self.session is None or turn.stopped:
            return False
        async with _db(self.profile_id).async_session_maker() as session:
            if await inputs.exists(session, self.chat_id, steer_id):
                return True
            row = inputs.new(self.chat_id, "steer", steer_id, payload)
            row.state = "sent"
            row.generation = turn.generation
            session.add(row)
            await session.commit()
            turn.sent_steers[steer_id] = row.id
            text = await self._render(session, [row])
        try:
            await self.session.send(ev.TurnInput(uid=steer_id, text=text, opens_turn=False))
        except Exception:  # noqa: BLE001 - it goes out with the next turn instead
            log.warning("steer couldn't be sent; it goes with the next turn", chat=self.chat_id)
            async with _db(self.profile_id).async_session_maker() as session:
                await inputs.mark(session, [row.id], "queued")
        return True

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

    async def stop(self, *, keep_generating: bool, stop_marker: bool = True) -> bool:
        from core.profile_context import ProfileScope

        gate = admission.gate(self.key)
        with ProfileScope(self.profile_id):
            async with self._queue_lock:
                # The loop reads its queue and starts a turn under this lock: the turn
                # found here is the one running, and inputs not in it are held below.
                turn = self.turn
                was_running = turn is not None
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
                        await inputs.hold(session, self.chat_id)
                        await session.commit()
                        for item in not_run:
                            await session.refresh(item)
                    await ledger.cancel_chat(self.key, keep_generating=bool(keep_generating))
            for item in not_run:
                await _ws().broadcast("chat_item_updated", {"chat_id": self.chat_id, "item": item.to_dict()})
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

    async def _run(self) -> None:
        from core.profile_context import ProfileScope

        with ProfileScope(self.profile_id):
            while True:
                self.wake.clear()
                try:
                    # Reading the queue and starting the turn are one step under the queue
                    # lock: a Stop sees either this turn or (after it) its held inputs.
                    async with self._queue_lock:
                        if self.ended:
                            return
                        batch = await self._next_batch()
                        if self.ended:
                            return  # forgotten while the queue was read: no further turn
                        turn = self._begin(batch) if batch else None
                except Exception:
                    log.exception("actor couldn't read its inputs", chat=self.chat_id)
                    return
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
                self._after_outcome(turn)
                if self.scope_kind is not None and turn is not None:
                    from . import scoped
                    try:
                        await scoped.turn_over(self, turn)
                    except Exception:  # noqa: BLE001 - the owner's bookkeeping never kills the actor
                        log.exception("a scoped chat's turn couldn't be reported", chat=self.chat_id)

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
        async with _db(self.profile_id).async_session_maker() as session:
            fresh = await inputs.queued(session, self.chat_id)
            if not fresh:
                return []
            held = await inputs.held(session, self.chat_id)
            pause = await admission.open_pause(session, self.chat_id)
            answers_ = [i for i in fresh if i.kind == "answer"]
            users = [i for i in fresh if i.kind in ("user", "steer", "owner")]
            if pause is not None:
                if answers_:
                    self.stopped = False
                    return answers_[:1] + [i for i in fresh if i.kind in ("notification", "wake")]
                if users:
                    await self._resolve_pauses(session, approved=False, interrupted=True)
                    self.stopped = False
                    return _owner_apart(_in_order(held + fresh))
                return []
            if held or self.stopped:
                # A Stop or a failed start holds inputs until the next message, answer or retry.
                if not users and not answers_ and not [i for i in fresh if i.kind == "continuation"]:
                    return []
                self.stopped = False
                return _owner_apart(_in_order(held + fresh))
            return _owner_apart(fresh)

    def _begin(self, batch: list) -> TurnState:
        """The turn exists (and admission opens for it) before anyone hears it started.

        Called under the queue lock, so a Stop from here on finds it, cancels
        its start and keeps its prompt back.
        """
        if any(r.kind in ("user", "steer", "answer", "continuation", "owner") and r.id not in self._retried
               for r in batch):
            # The user's own message (or retry) starts afresh: its error shows, the backoff restarts.
            self._failures = 0
            self._cancel_retry()
        self._retried = set()
        self.generation += 1
        self.turn = TurnState(generation=self.generation, uid=str(uuid.uuid4()), input_ids=[r.id for r in batch],
                              projection=Projection(self.chat_id, _ws()))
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
        async with _db(self.profile_id).async_session_maker() as session:
            if turn is not None:
                await inputs.hold(session, self.chat_id, [*turn.input_ids, *turn.sent_steers.values()],
                                  retake=retake)
                await session.commit()
            if self._failures == 0:
                await errors.write(session, _ws(), self.chat_id, error)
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
                if self.stopped or self.ended or seq != self._retry_seq:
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

    async def _render(self, session, rows: list) -> str:
        from agent.v2.conversation import _item_to_message
        from database import ChatItem

        parts = []
        for row in rows:
            data = inputs.payload(row)
            if row.kind in ("user", "steer", "owner"):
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
                    parts.append(await answers.run_approved(self.grant, row))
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
                await self._hold(session, batch)
                await self._end_with_error(errors.tools_not_connected(str(exc)), session=session)
                await self.close()
                return
            except _NotReady as exc:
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
        hidden = CLAUDE_CHAT_HIDDEN if kind is None else frozenset()
        token, grant = grants.issue_chat(profile_id=self.profile_id, chat_id=self.chat_id, workspace_dir=workspace,
                                         tool_scope=scope, generation=self.generation, model_slug=route.model_slug,
                                         hidden=hidden)
        from core.listener import port
        from .prompts import system_prompt

        prompt = await system_prompt(session, chat)
        tool_names = chat_tool_names(scope, hidden, profile_id=self.profile_id, chat_id=self.chat_id)
        spec = ev.SessionSpec(
            program=str(located.path), declared_env=declared, cwd=workspace,
            system_prompt=prompt,
            mcp_url=f"http://127.0.0.1:{port()}/agent-mcp/", mcp_token=token,
            tool_names=tool_names, model=route.model_id, effort=route.effort,
            resume=resume, subagents=claude_subagents(prompt, tool_names) if kind is None else {},
            max_turns=kind.max_steps if kind is not None else None,
        )
        harness = ClaudeSession(spec)
        if kind is None:
            await _prepare_workspace(workspace, chat)
        try:
            await harness.start()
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
        unknown = await intents.outcome_unknown(session, self.chat_id)
        if unknown:
            extra.append(intents.describe_unknown(unknown))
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
            if ledger.running_for_chat(self.key):
                state["seen"] = now  # a call of the chat is running: that's activity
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
                                               session_id=self.session.session_id, user_uid=turn.uid)
                elif isinstance(event, ev.Reasoning):
                    await turn.projection.reasoning(session, event.text)
                elif isinstance(event, ev.ToolResultCommitted):
                    if event.tool_use_id in turn.paused:
                        # The pause's result is in: interrupt first, before the harness
                        # asks the model for more.
                        await self.session.interrupt()
                    if self.grant is not None:
                        await dispatch.confirm_delivered(self.grant, event.tool_use_id, event.text)
                elif isinstance(event, ev.Compacted):
                    self.context_digest = None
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
                    if event.taken_in is not None:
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
        if not turn.stopped and not turn.paused:
            # Calls the harness gave up on without a cancel (Claude's idle timeout) are settled.
            # After a failed turn the retry carries their results, so nothing else is told.
            for run in ledger.running_for_chat(self.key):
                if run.tool_name not in OWN_LOOP:
                    task = asyncio.create_task(self._settle_left_running(run, notify=not turn.failed))
                    self._settling.add(task)
                    task.add_done_callback(self._settling.discard)
        ws = _ws()
        async with _db(self.profile_id).async_session_maker() as session:
            # Sent but never echoed: back in the queue, delivered once with the next turn
            # (held after a Stop or a failure, until the next message or retry).
            requeued = await inputs.requeue_unconsumed(
                session, self.chat_id, to="held" if turn.stopped or turn.failed else "queued")
            await turn.projection.finish(session)
            error = getattr(turn.projection, "error", None)
            if error is not None:
                await errors.write(session, ws, self.chat_id, error)
            await self._save_session(session)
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
                                item_metadata=json.dumps({"runtime_job": run.job_id}))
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
        if self.turn is not None:
            self.turn.error = error
        if session is None:
            async with _db(self.profile_id).async_session_maker() as fresh:
                await errors.write(fresh, ws, self.chat_id, error)
        else:
            await errors.write(session, ws, self.chat_id, error)
        await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})

    async def _resolve_pauses(self, session, *, approved: bool, interrupted: bool) -> None:
        from database import ChatItem, RuntimePause
        from sqlalchemy import select

        open_rows = (await session.execute(select(RuntimePause).where(
            RuntimePause.chat_id == self.chat_id, RuntimePause.state == "open"))).scalars().all()
        created = []
        for pause in open_rows:
            pause.state = "resolved"
            pause.resolved_at = datetime.utcnow()
            request = (await session.execute(select(ChatItem.id).where(
                ChatItem.chat_id == self.chat_id, ChatItem.item_type == "hitl_request")
                .order_by(ChatItem.id.desc()).limit(1))).scalar_one_or_none()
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
    return sorted({r.id: r for r in rows}.values(), key=lambda r: r.id)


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
        await materialize_tool_fs_with_lora_notes(ProviderRegistry.get_instance(), workspace)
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
    from sqlalchemy import select

    from .ledger import Receipt

    rows = (await session.execute(select(RuntimeJob).where(
        RuntimeJob.chat_id == chat_id, RuntimeJob.receipt.is_not(None), RuntimeJob.deleted_at.is_(None),
        RuntimeJob.state.in_(("done", "failed", "detached", "cancelled"))).order_by(RuntimeJob.id))).scalars().all()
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

    async def shutdown(self) -> None:
        for actor in list(self._actors.values()):
            with suppress(Exception):
                await actor.close()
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
                await settle_lost_jobs(session, profile_id)
                await intents.reconcile(session)
                await inputs.requeue_all_sent(session)
                pending += [(profile_id, chat_id) for chat_id in await inputs.chats_with_queued(session)]
    return pending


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
    for profile_id, chat_id in pending:
        actors.get(profile_id, chat_id).signal()
