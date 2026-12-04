"""One actor per runtime chat: the only owner of its turns.

Every input reaches the actor through the durable queue (``inputs``). An
idle actor takes the queued inputs and runs one turn: it makes sure a
harness session is attached (resumed with a fresh token, or a new one seeded
from the chat items), sends the inputs as one user message with the context
block, and projects the harness's events into chat items until the turn
ends.

- Steers go to the harness at once, carrying our uuid. The harness echoing
  that uuid is the only evidence that a steer was taken in; the steer's chat
  item is written then. A steer with no echo by the end of the turn goes out
  again as the next turn (once: its uid dedupes it).
- A pause (``ask_user`` or a permission card) recorded by dispatch makes the
  actor interrupt the turn once the harness has committed that call's result
  (2 s fallback). The answer, written with its input in one transaction,
  starts the next turn.
- Stop fences admission and carries out each running job's decision
  (detach with "keep generating", otherwise kill) under the admission lock,
  so no call is admitted between the two; it cancels a Claude start still in
  progress (the prompt never goes out), interrupts the harness, resolves
  open pauses and writes the stop marker. Inputs accepted but not yet taken
  in stay queued; after a Stop (or a failed start) only a new user message,
  an answer or a retry starts a turn, and the held inputs go out with it.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from core.logging import get_logger

from . import admission, context_block, dispatch, errors, inputs, intents, seeding, sessions
from .drivers import base as ev
from .drivers.claude import ClaudeSession, SessionLost, ToolsNotConnected
from .ledger import ledger
from .mcp.grants import ChatGrant, grants
from .projection import Projection
from .routing import Route, chat_route

log = get_logger(__name__)

PAUSE_COMMIT_FALLBACK_SECONDS = 2.0
STEER_GRACE_SECONDS = 3.0
IDLE_CLOSE_SECONDS = 600.0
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
    accepted_steers: set[str] = field(default_factory=set)
    accepted: bool = False
    paused: set[str] = field(default_factory=set)
    rate_limited: Optional[int] = None
    limit_hit: bool = False
    stopped: bool = False
    sent: bool = False  # the turn's prompt went out to the harness
    told: list[int] = field(default_factory=list)  # jobs whose late results this turn's prompt carries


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
        # Inputs up to this id wait (a Stop, or a turn that failed to start) until a
        # new user message, answer or retry comes; then they go out with it.
        self.held_through: Optional[int] = None
        self.stop_epoch = 0
        self._starting: Optional[asyncio.Task] = None
        self.tools_lost = False
        self.context_digest: Optional[str] = None
        self.context_version = 0
        # What the warm process was started with (sessions.fingerprint), and the
        # sign-in it ran under when Stimma knew it.
        self.fingerprint: Optional[str] = None
        self.account: Optional[str] = None
        self.retire = False  # close the process once the running turn ends
        self._idle_close: Optional[asyncio.TimerHandle] = None
        self.turn_done = asyncio.Event()

    # -- outside entry points ---------------------------------------------------

    @property
    def running(self) -> bool:
        return self.turn is not None

    def signal(self) -> None:
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name=f"chat-actor-{self.chat_id}")

    async def steer(self, steer_id: str, payload: dict) -> bool:
        """Deliver a message into the running turn. False when no turn runs."""
        turn = self.turn
        if turn is None or self.session is None:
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

        turn = self.turn
        was_running = turn is not None
        self.stop_epoch += 1
        self.stopped = True
        if turn is not None:
            turn.stopped = True
        gate = admission.gate(self.key)
        with ProfileScope(self.profile_id):
            # Under the lock admission holds while it admits a call: a call is either
            # admitted (and then swept here) or sees the fence; nothing slips between.
            async with gate.lock:
                admission.fence(self.key, "stop")
                async with _db(self.profile_id).async_session_maker() as session:
                    self.held_through = await inputs.last_id(session, self.chat_id)
                    stopped_jobs = await ledger.set_decision(session, self.chat_id,
                                                             "detach" if keep_generating else "kill")
                    # A hard Stop fences the stopped jobs' generations at the queue first.
                    fenced = [] if keep_generating else await intents.fence_for_stop(session, stopped_jobs)
                    await session.commit()
                await ledger.cancel_chat(self.key, keep_generating=bool(keep_generating))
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
                epoch = self.stop_epoch
                try:
                    batch = await self._next_batch()
                except Exception:
                    log.exception("actor couldn't read its inputs", chat=self.chat_id)
                    return
                if batch and epoch != self.stop_epoch:
                    continue  # a Stop came while the queue was read: read again under it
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
                self.turn_done.clear()
                try:
                    await self._turn(batch)
                except Exception as exc:  # noqa: BLE001 - one failed turn never kills the actor
                    log.exception("runtime turn failed", chat=self.chat_id)
                    await self._end_with_error(errors.TurnError("harness_error", "Claude stopped with an error. "
                                                                "Try again.", raw=f"{type(exc).__name__}: {exc}"))
                finally:
                    self.turn = None
                    self.turn_done.set()
                if self.retire:
                    # The profile's persistence or identity changed during the turn.
                    self.retire = False
                    await self.close()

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
            queued = await inputs.queued(session, self.chat_id)
            if not queued:
                return []
            held = self.held_through
            fresh = [i for i in queued if held is None or i.id > held]
            pause = await admission.open_pause(session, self.chat_id)
            answers = [i for i in fresh if i.kind == "answer"]
            users = [i for i in fresh if i.kind in ("user", "steer")]
            if pause is not None:
                if answers:
                    self._release()
                    return answers[:1] + [i for i in queued if i.kind in ("notification", "wake")]
                if users:
                    await self._resolve_pauses(session, approved=False, interrupted=True)
                    self._release()
                    return queued
                return []
            if held is not None or self.stopped:
                if not users and not answers and not [i for i in fresh if i.kind == "continuation"]:
                    return []
                self._release()
            return queued

    def _release(self) -> None:
        self.held_through = None
        self.stopped = False

    def _hold(self, batch: list) -> None:
        """The batch stays queued, waiting for the next user message, answer or retry."""
        top = max((r.id for r in batch), default=0)
        self.held_through = max(self.held_through or 0, top)

    async def _render(self, session, rows: list) -> str:
        from agent.v2.conversation import _item_to_message
        from database import ChatItem

        parts = []
        for row in rows:
            data = inputs.payload(row)
            if row.kind in ("user", "steer"):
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
                    from .answers import run_approved
                    parts.append(await run_approved(self.grant, row))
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
        self.generation += 1
        # The turn exists (and admission opens for it) before anyone hears it started,
        # so a Stop from here on finds it, cancels its start and keeps its prompt back.
        turn = self.turn = TurnState(generation=self.generation, uid=str(uuid.uuid4()),
                                     input_ids=[r.id for r in batch], projection=Projection(self.chat_id, ws))
        admission.reopen(self.key)
        await ws.broadcast("agent_started", {"chat_id": self.chat_id})
        async with _db(self.profile_id).async_session_maker() as session:
            chat = await session.get(Chat, self.chat_id)
            if chat is None or chat.deleted_at is not None:
                await inputs.mark(session, [r.id for r in batch], "dropped")
                return
            route = await chat_route(session, chat)
            if route is None:
                await inputs.mark(session, [r.id for r in batch], "dropped")
                await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "completed"})
                return
            first_source = min((r.source_item_id for r in batch if r.source_item_id), default=None)
            prior = await seeding.history(session, self.chat_id, before_id=first_source)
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
                self._hold(batch)
                await self._end_with_error(errors.tools_not_connected(str(exc)), session=session)
                await self.close()
                return
            except _NotReady as exc:
                self._hold(batch)
                await self._end_with_error(exc.error, session=session)
                return
            finally:
                self._starting = None
            if turn.stopped:
                return await self._unsent()
            text = await self._compose(session, chat, route, batch, prior if seed_needed else None)
            if turn.stopped:
                return await self._unsent()
            await inputs.mark(session, [r.id for r in batch], "sent", generation=self.generation)
            for row in batch:
                if row.kind == "steer":
                    turn.sent_steers[row.input_uid] = row.id
        if turn.stopped:
            # Stopped while the inputs were marked: they go back, held, unsent.
            async with _db(self.profile_id).async_session_maker() as session:
                await inputs.mark(session, turn.input_ids, "queued")
            return await self._unsent()
        try:
            turn.sent = True
            await self.session.send(ev.TurnInput(uid=turn.uid, text=text, opens_turn=True))
            await self._consume()
        except (SessionLost, ToolsNotConnected) as exc:
            await self.close()
            await self._end_with_error(errors.tools_not_connected(str(exc)) if isinstance(exc, ToolsNotConnected)
                                       else errors.TurnError("harness_error", "Claude stopped unexpectedly. Try again.",
                                                             raw=str(exc)))
        finally:
            await self._after_turn()

    async def _ensure_session(self, session, chat, route: Route, prior: list) -> bool:
        """Attach a harness session for this turn. True when it must be seeded."""
        from ai_connections.claude import provider as claude
        from ai_connections import claude_launch
        from config import get_settings

        from .mcp.tools import chat_tool_names
        from .tool_calls import execution_workspace_dir

        located = await claude.locate()
        if located is None:
            raise _NotReady(errors.not_installed())
        settings = get_settings()
        provider = next((p for p in settings.llm_providers if p.id == route.provider_id), None)
        declared = claude.chat_env(located, dict(getattr(provider, "env", {}) or {}))
        config = sessions.config_dir(claude_launch.environment(declared))
        persist = not _profile_has_pin(self.profile_id)
        bind = sessions.binding(self.profile_id, route.provider_id, config)
        revision = seeding.revision(prior)
        row = await sessions.current(session, self.chat_id)
        workspace = str(execution_workspace_dir(chat))
        fingerprint = sessions.fingerprint(persist=persist, binding=bind, program=str(located.path),
                                           declared=declared, model=route.model_id, effort=route.effort)
        account = _known_account(claude, located)

        warm = (self.session is not None and self.session.client is not None and not self.tools_lost
                and grants.is_live(self.grant) and row is not None and row.id == self.session_row_id and row.binding == bind
                and row.transcript_revision == revision and self.route == route
                and self.fingerprint == fingerprint and not (account and self.account and account != self.account))
        if warm:
            await self.session.turn_check()
            return False

        await self.close()
        why = sessions.needs_fresh(row, bind=bind, revision=revision, persist=persist)
        resume = row.vendor_session_id if why is None else None
        token, grant = grants.issue_chat(profile_id=self.profile_id, chat_id=self.chat_id, workspace_dir=workspace,
                                         tool_scope="agent", generation=self.generation)
        from core.listener import port
        from .prompts import system_prompt

        spec = ev.SessionSpec(
            program=str(located.path), declared_env=declared, cwd=workspace,
            system_prompt=await system_prompt(session, chat),
            mcp_url=f"http://127.0.0.1:{port()}/agent-mcp/", mcp_token=token,
            tool_names=chat_tool_names("agent"), model=route.model_id, effort=route.effort,
            resume=resume, persist=persist,
        )
        harness = ClaudeSession(spec)
        await _prepare_workspace(workspace, chat)
        await harness.start()
        from .mcp.endpoint import endpoint
        if not {"initialize", "tools/list"} <= endpoint.attached(grant.grant_id):
            await harness.close()
            raise ToolsNotConnected("the session never listed Stimma's tools")
        self.session, self.grant, self.route, self.tools_lost = harness, grant, route, False
        self.fingerprint, self.account = fingerprint, account
        self.context_digest = None
        if resume is None:
            if row is not None:
                row.state = "stale"
            from database import RuntimeSession
            row = RuntimeSession(chat_id=self.chat_id, driver="claude", model=route.model_id, binding=bind,
                                 persist=persist, transcript_revision=revision, state="active")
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

    async def _compose(self, session, chat, route: Route, batch: list, seed_items: Optional[list]) -> str:
        parts = []
        if seed_items:
            parts.append(seeding.seed_text(seed_items))
        extra = []
        unknown = await intents.outcome_unknown(session, self.chat_id)
        if unknown:
            extra.append(intents.describe_unknown(unknown))
        undelivered, told = await _undelivered_receipts(session, self.chat_id)
        if undelivered:
            extra.append(undelivered)
            if self.turn is not None:
                self.turn.told = told
        refused = [r for r in batch if r.kind == "answer"]
        if refused:
            listed = await _refused_note(session, self.chat_id)
            if listed:
                extra.append(listed)
        artifact = next((inputs.payload(r).get("artifact_context") for r in batch
                         if inputs.payload(r).get("artifact_context")), None)
        from .tool_calls import execution_workspace_dir
        body = await context_block.body(session, chat, str(execution_workspace_dir(chat)), route.model_slug,
                                        artifact_context=artifact, extra=extra)
        digest = context_block.digest(body)
        if digest != self.context_digest:
            self.context_version += 1
            parts.append(context_block.wrap(body, self.context_version))
            self.context_digest = digest
        parts.append(await self._render(session, batch))
        return "\n\n".join(p for p in parts if p)

    async def _consume(self) -> None:
        turn = self.turn
        assert turn is not None and self.session is not None
        loop = asyncio.get_running_loop()
        expect_more = 0
        # Set once the turn has ended with a steer sent but not yet echoed: events
        # are read (and handled as usual) until then, waiting for that echo.
        grace_until: Optional[float] = None
        async with _db(self.profile_id).async_session_maker() as session:
            events = self.session.events()
            while True:
                try:
                    if grace_until is None:
                        event = await asyncio.wait_for(events.__anext__(), timeout=3600)
                    else:
                        event = await asyncio.wait_for(events.__anext__(),
                                                       timeout=max(0.0, grace_until - loop.time()))
                except StopAsyncIteration:
                    if grace_until is not None:
                        break
                    raise SessionLost("Claude Code ended")
                except asyncio.TimeoutError:
                    if grace_until is not None:
                        break  # no echo in time: the steer goes out again with the next turn
                    raise
                if isinstance(event, ev.Accepted):
                    await self._accepted(session, turn, event.uid)
                    if grace_until is not None and event.uid in turn.accepted_steers:
                        # The late steer was taken in: it opens one more turn.
                        grace_until = None
                        expect_more += 1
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
                        turn.projection.error = errors.from_turn(event.result, event.api_error_status, event.subtype,
                                                                 turn.rate_limited, turn.limit_hit)
                    # A steer the harness took in after its last answer opens one more turn.
                    pending = [u for u in turn.accepted_steers if event.taken_in is None or u not in event.taken_in]
                    if event.taken_in is not None:
                        for u in event.taken_in:
                            turn.accepted_steers.discard(u)
                    if pending and not turn.stopped and not turn.paused and expect_more < len(pending):
                        expect_more += 1
                        continue
                    if (not turn.stopped and not turn.paused and set(turn.sent_steers) - turn.accepted_steers
                            and expect_more == 0):
                        # Sent but not yet echoed: give the harness a moment to take it in,
                        # reading whatever comes meanwhile.
                        if grace_until is None:
                            grace_until = loop.time() + STEER_GRACE_SECONDS
                        continue
                    break

    async def _accepted(self, session, turn: TurnState, uid: str) -> None:
        """The harness echoed one of our inputs: the only evidence it was taken in."""
        from database import RuntimeInput
        from sqlalchemy import select

        if uid == turn.uid:
            if turn.accepted:
                return
            turn.accepted = True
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
        row = await session.get(RuntimeInput, input_id)
        if row is not None:
            await turn.projection.taken_in(session, [row])

    async def _after_turn(self) -> None:
        turn = self.turn
        if turn is None:
            return
        ws = _ws()
        async with _db(self.profile_id).async_session_maker() as session:
            # Sent but never echoed: back in the queue, delivered once with the next turn.
            requeued = await inputs.requeue_unconsumed(session, self.chat_id)
            await turn.projection.finish(session)
            error = getattr(turn.projection, "error", None)
            if error is not None:
                await errors.write(session, ws, self.chat_id, error)
            await self._save_session(session)
        if turn.stopped:
            return  # Stop announces its own agent_stopped, after the stop marker
        if turn.paused:
            return  # waiting on the user; the card is up
        if error is not None:
            await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "error", "error": error.message})
        else:
            await ws.broadcast("agent_stopped", {"chat_id": self.chat_id, "reason": "completed"})
        if requeued and not self.stopped:
            self.wake.set()

    async def _save_session(self, session) -> None:
        from database import RuntimeSession

        if self.session_row_id is None or self.session is None:
            return
        row = await session.get(RuntimeSession, self.session_row_id)
        if row is None:
            return
        if self.session.session_id:
            row.vendor_session_id = self.session.session_id
            if row.persist:
                from ai_connections import claude_launch
                config = sessions.config_dir(claude_launch.environment(self.session.spec.declared_env))
                sessions.add_files(row, sessions.transcript_files(config, self.session.spec.cwd,
                                                                  self.session.session_id))
        row.transcript_revision = seeding.revision(await seeding.history(session, self.chat_id))
        await session.commit()

    async def _end_with_error(self, error: errors.TurnError, session=None) -> None:
        ws = _ws()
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


class _NotReady(Exception):
    def __init__(self, error: errors.TurnError) -> None:
        super().__init__(error.message)
        self.error = error


def _profile_has_pin(profile_id: str) -> bool:
    try:
        from config import get_settings
        profile = next((p for p in get_settings().profiles if p.id == profile_id), None)
        return bool(profile is not None and (getattr(profile, "pin_hash", None) or getattr(profile, "pin", None)))
    except Exception:  # noqa: BLE001
        return False


def _known_account(connection, located) -> Optional[str]:
    """The sign-in the connection last reported for this program, if it has one cached (never asks)."""
    cached = getattr(connection, "_status_cache", None)
    try:
        if cached and cached[1][0] == str(located.path):
            return getattr(cached[2], "account", None) or None
    except (IndexError, TypeError):
        pass
    return None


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


async def _undelivered_receipts(session, chat_id: int) -> tuple[str, list[int]]:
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
        if receipt is None or receipt.delivered:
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
        return sorted(c for (p, c), a in self._actors.items() if p == profile_id and a.running)

    def _on_pause(self, chat_key: tuple[str, int], tool_use_id: str) -> None:
        actor = self._actors.get(chat_key)
        if actor is not None:
            actor.pause_recorded(tool_use_id)

    def _on_stale(self, grant: ChatGrant) -> None:
        actor = self._actors.get(grant.chat_key)
        if actor is not None:
            actor.tools_lost = True

    async def profile_changed(self, profile_id: str) -> None:
        """A profile's persistence or identity changed (a PIN set or removed): no warm process carries on.

        Idle processes close now; one running a turn closes when the turn ends.
        The next turn starts a process with the profile's new settings.
        """
        for (owner, _), actor in list(self._actors.items()):
            if owner != profile_id:
                continue
            if actor.running:
                actor.retire = True
            else:
                await actor.close()

    async def forget(self, profile_id: str, chat_id: int) -> None:
        actor = self._actors.pop((profile_id, chat_id), None)
        if actor is not None:
            if actor.running:
                await actor.stop(keep_generating=False, stop_marker=False)
            await actor.close()
        else:
            grants.revoke_chat(profile_id, chat_id)
        admission.forget((profile_id, chat_id))

    async def shutdown(self) -> None:
        for actor in list(self._actors.values()):
            with suppress(Exception):
                await actor.close()
        self._actors.clear()


actors = ActorRegistry()


async def recover(*, serving=None) -> None:
    """At startup: settle lost jobs and intents and requeue inputs; then pick up queued inputs.

    The actors start only once Stimma's tools are reachable (``serving``,
    by default the MCP endpoint and the backend's listener both answering):
    a harness started earlier can't attach its tools, and its turn would fail.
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
                await settle_lost_jobs(session, profile_id)
                await intents.reconcile(session)
                await inputs.requeue_all_sent(session)
                pending += [(profile_id, chat_id) for chat_id in await inputs.chats_with_queued(session)]
    if not pending:
        return
    if serving is None:
        from .mcp.endpoint import endpoint
        serving = endpoint.wait_until_serving
    if not await serving():
        # A turn that can't attach keeps its inputs queued for the next message.
        log.warning("Stimma's tools aren't reachable yet; starting queued chats anyway")
    for profile_id, chat_id in pending:
        actors.get(profile_id, chat_id).signal()
