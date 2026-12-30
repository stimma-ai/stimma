"""The job ledger: every tool call the runtime runs, its running task, and its result receipt.

Each call the runtime admits gets a ``runtime_jobs`` row before the tool runs.
The ledger, not the MCP request handler, owns the task that runs it, so a
cancel from the harness can't take a running job down by accident: what a
cancel means is the job's ``decision``:

- ``detach``: Stop with "keep generating", a pause, or the call passing
  :data:`DETACH_AFTER_SECONDS`. A ``run_code``/``run_file`` moves to the
  background and the call's result is its ``bg-N`` handle.
- ``kill``: Stop. The task is canceled.
- ``none``: a harness cancel with no decision (an interrupt we didn't ask
  for) kills too.

The result (or detach handle) is written as the job's receipt, in the same
commit as the tool_result chat item, before it is returned over MCP. A call
the harness retries with the same tool_use_id gets the receipt back instead
of a second run.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger

log = get_logger(__name__)

# No tool call stays open longer than this: a detachable job moves to the background.
DETACH_AFTER_SECONDS = 120.0
DETACHABLE = frozenset({"run_code", "run_file"})
# Calls that run a model loop of their own (a delegated task): they end with their turn, never detach.
OWN_LOOP = frozenset({"delegate"})
LOOP_END_SECONDS = 5.0
FINAL = frozenset({"done", "failed", "cancelled", "interrupted", "outcome_unknown", "refused"})


def args_hash(name: str, args: Any) -> str:
    body = json.dumps({"name": name, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


@dataclass
class Receipt:
    """What the model is given for one call: text and image blocks, and whether it failed."""
    content: list[dict]
    is_error: bool = False
    delivered: bool = False
    # In-process only. A replay doesn't display media again. The id already
    # lives on the job row and chat item, so it needn't be stored here too.
    showed_media: bool = False
    job_id: Optional[int] = None

    def to_json(self) -> str:
        return json.dumps({"content": self.content, "is_error": self.is_error, "delivered": self.delivered})

    @classmethod
    def from_json(cls, raw: Optional[str]) -> Optional["Receipt"]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if (not isinstance(data, dict) or not isinstance(data.get("content"), list)
                or not all(isinstance(block, dict) for block in data["content"])):
            return None
        return cls(content=data["content"], is_error=bool(data.get("is_error")),
                   delivered=bool(data.get("delivered")))

    @classmethod
    def text(cls, text: str, *, is_error: bool = False) -> "Receipt":
        return cls(content=[{"type": "text", "text": text}], is_error=is_error)

    def summary(self, limit: int = 400) -> str:
        texts = [c.get("text", "") for c in self.content if c.get("type") == "text"]
        joined = " ".join(t for t in texts if t).strip()
        return joined[:limit] + ("…" if len(joined) > limit else "")


@dataclass
class Running:
    job_id: int
    chat_key: tuple[str, int]
    tool_name: str
    task: asyncio.Task
    started: float
    detach_timer: Optional[asyncio.TimerHandle] = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    receipt: Optional[Receipt] = None
    # Settling it after its turn ended has been taken on (once per job, however many turns end).
    settle_claimed: bool = False
    grant_id: Optional[str] = None  # the grant whose call this is (a delegated task's own, for one)

    @property
    def key(self) -> tuple[str, int]:
        return self.chat_key[0], self.job_id


class Ledger:
    """Process-wide registry of running jobs; the rows are the durable record.

    Job ids are per profile database, so every running job is keyed by
    ``(profile_id, job_id)``: two profiles can each have a job 1.
    """

    def __init__(self) -> None:
        self._running: dict[tuple[str, int], Running] = {}

    # -- rows ---------------------------------------------------------------

    @staticmethod
    async def find(session: AsyncSession, chat_id: int, tool_use_id: str):
        from database import RuntimeJob
        return (await session.execute(
            select(RuntimeJob).where(RuntimeJob.chat_id == chat_id, RuntimeJob.tool_use_id == tool_use_id,
                                     RuntimeJob.deleted_at.is_(None)).order_by(RuntimeJob.id.desc()).limit(1)
        )).scalar_one_or_none()

    @staticmethod
    def new_row(chat_id: int, generation: int, tool_use_id: str, name: str, args: dict, *, state: str = "admitted"):
        from database import RuntimeJob
        return RuntimeJob(
            chat_id=chat_id, generation=generation, tool_use_id=tool_use_id, tool_name=name,
            args_hash=args_hash(name, args), args_json=json.dumps(args, default=str),
            intent_id=f"intent-{uuid.uuid4().hex}", state=state,
        )

    @staticmethod
    async def write_receipt(session: AsyncSession, job_id: int, receipt: Receipt, state: str,
                            bg_id: Optional[str] = None, *, clear_args: bool = False) -> None:
        from database import RuntimeJob
        values: dict[str, Any] = {"receipt": receipt.to_json(), "state": state}
        if state in FINAL:
            values["settled_at"] = datetime.utcnow()
        if clear_args:
            # A normal call already has a tool_call item. An approval is also
            # an execution claim and can be a saved delegate continuation.
            from sqlalchemy import case
            values["args_json"] = case(
                (RuntimeJob.tool_use_id.endswith(":approved"), RuntimeJob.args_json), else_="{}",
            )
        if bg_id:
            values["bg_id"] = bg_id
        await session.execute(update(RuntimeJob).where(RuntimeJob.id == job_id).values(**values))

    @staticmethod
    async def mark_delivered(session: AsyncSession, job_id: int) -> None:
        from database import RuntimeJob
        # The harness can acknowledge a cached result after permanent delete
        # scrubbed its content. Change only the delivery bit on the current row.
        await session.execute(update(RuntimeJob).where(
            RuntimeJob.id == job_id, func.json_valid(RuntimeJob.receipt),
        ).values(receipt=func.json_set(RuntimeJob.receipt, "$.delivered", func.json("true"))))
        await session.commit()

    # -- running ------------------------------------------------------------

    def running(self, profile_id: str, job_id: int) -> Optional[Running]:
        return self._running.get((profile_id, job_id))

    def running_for_chat(self, chat_key: tuple[str, int]) -> list[Running]:
        return [r for r in self._running.values() if r.chat_key == chat_key]

    def running_for_grant(self, grant_id: str) -> list[Running]:
        return [r for r in self._running.values() if r.grant_id == grant_id]

    def start(self, job_id: int, chat_key: tuple[str, int], tool_name: str,
              work: Callable[[], Awaitable[Receipt]], *, grant_id: Optional[str] = None) -> Running:
        """Run ``work`` under the ledger. Its task is never canceled by the caller's cancel."""
        loop = asyncio.get_running_loop()
        key = (chat_key[0], job_id)
        run: Running

        async def body() -> Receipt:
            try:
                return await work()
            finally:
                if run.detach_timer is not None:
                    run.detach_timer.cancel()
                if self._running.get(key) is run:
                    del self._running[key]
                run.done.set()

        task = asyncio.create_task(body(), name=f"runtime-job-{chat_key[0]}-{job_id}")
        run = Running(job_id=job_id, chat_key=chat_key, tool_name=tool_name, task=task, started=loop.time(),
                      grant_id=grant_id)
        self._running[key] = run
        if tool_name in DETACHABLE:
            run.detach_timer = loop.call_later(DETACH_AFTER_SECONDS, lambda: self._long(key))
        return run

    def _long(self, key: tuple[str, int]) -> None:
        """The call passed its time: move it to the background."""
        if key not in self._running:
            return
        asyncio.create_task(self.detach(key, reason="long", wake=True))

    async def detach(self, key: tuple[str, int], *, reason: str, wake: bool) -> bool:
        """Move a running run_code/run_file (``(profile_id, job_id)``) to the background. True if asked to."""
        run = self._running.get(key)
        if run is None or run.tool_name not in DETACHABLE:
            return False
        from agent.v2 import background as bg
        from core.profile_context import ProfileScope

        with ProfileScope(run.chat_key[0]):
            fg = bg.get_foreground(run.chat_key[1], job_id=run.job_id)
        if fg is None:
            return False
        fg.detach_wake = wake
        fg.detach_reason = reason
        fg.detach_requested.set()
        log.info("runtime job detaching", job=run.job_id, reason=reason)
        return True

    async def set_decision(self, session: AsyncSession, chat_id: int, decision: str) -> list[int]:
        """Record what a cancel means for this chat's running jobs. Returns their ids.

        The caller commits, so a Stop's decision and its generation fence are
        one transaction.
        """
        from database import RuntimeJob
        rows = (await session.execute(
            select(RuntimeJob).where(RuntimeJob.chat_id == chat_id, RuntimeJob.state.in_(("admitted", "running")),
                                     RuntimeJob.deleted_at.is_(None))
        )).scalars().all()
        for row in rows:
            row.decision = decision
        return [row.id for row in rows]

    @staticmethod
    async def cancel_unstarted(session: AsyncSession, chat_id: int) -> list[int]:
        """Stop: calls admitted but not started (an approval waiting for its turn) never run. Returns their ids.

        Each one settles as ``cancelled`` with a "not run" receipt, so nothing
        (a later turn reopening admission included) can start it. The caller
        commits.
        """
        from database import RuntimeJob

        from .admission import STOPPED_TEXT

        rows = (await session.execute(
            select(RuntimeJob).where(RuntimeJob.chat_id == chat_id, RuntimeJob.state == "admitted",
                                     RuntimeJob.receipt.is_(None), RuntimeJob.deleted_at.is_(None))
        )).scalars().all()
        now = datetime.utcnow()
        for row in rows:
            row.decision = "kill"
            row.state = "cancelled"
            row.receipt = Receipt.text(STOPPED_TEXT, is_error=True).to_json()
            row.settled_at = now
        return [row.id for row in rows]

    async def canceled_by_harness(self, session: AsyncSession, key: tuple[str, int]) -> None:
        """The harness canceled the call (interrupt or Stop): carry out the job's decision."""
        from database import RuntimeJob
        run = self._running.get(key)
        if run is None or run.task.cancelling():
            return  # already being canceled (Stop got there first): let it write its receipt
        row = await session.get(RuntimeJob, run.job_id)
        decision = row.decision if row is not None else "kill"
        if decision == "detach" and await self.detach(key, reason="stop", wake=True):
            return
        if decision == "detach" and run.tool_name not in DETACHABLE and run.tool_name not in OWN_LOOP:
            return  # finishes on its own; its receipt is kept for the next turn
        run.task.cancel()

    async def end_own_loops(self, chat_key: tuple[str, int]) -> int:
        """The chat's turn is over: a delegated task still running (its own model loop) ends with it.

        It never outlives the turn that waits for its result: running beside
        the next turn, it would be a second loop driving the chat's tools.
        Returns how many were canceled.
        """
        runs = [r for r in self.running_for_chat(chat_key) if r.tool_name in OWN_LOOP]
        for run in runs:
            run.task.cancel()
        if runs:
            await asyncio.wait([r.task for r in runs], timeout=LOOP_END_SECONDS)
        return len(runs)

    async def cancel_chat(self, chat_key: tuple[str, int], *, keep_generating: bool) -> None:
        """Stop: detach what can keep generating (when asked), cancel the rest."""
        for run in self.running_for_chat(chat_key):
            if keep_generating and await self.detach(run.key, reason="stop", wake=True):
                continue
            run.task.cancel()


ledger = Ledger()


async def settle_lost_jobs(session: AsyncSession, profile_id: str, *, commit: bool = True) -> list[int]:
    """After a restart: the profile's jobs that were still running are interrupted. Returns their ids.

    A job moved to the background (``detached``) keeps that state after its
    run finishes; the run's notification in the chat says how it ended. One
    with a notification is settled by it; one without one lived only in the
    old process and is interrupted too. Generations are reconciled
    separately (``intents.reconcile``); a job's own receipt, if it was
    written, stands.
    """
    from database import RuntimeJob
    rows = (await session.execute(
        select(RuntimeJob).where(RuntimeJob.state.in_(("admitted", "running", "detached")),
                                 RuntimeJob.deleted_at.is_(None))
    )).scalars().all()
    told = await _told_runs(session, {row.chat_id for row in rows if row.state == "detached"})

    def ended_for(row) -> Optional[str]:
        # Background ids start over after a restart (bg-1 again): only a notice written after
        # this job started is about it.
        started = row.started_at or datetime.min
        return next((state for at, state in told.get((row.chat_id, row.bg_id), []) if at and at >= started), None)

    lost = []
    for row in rows:
        if ledger.running(profile_id, row.id) is not None:
            continue
        ended = ended_for(row) if row.state == "detached" else None
        if ended is not None:
            row.state = {"failed": "failed", "interrupted": "interrupted"}.get(ended, "done")
        else:
            row.state = "interrupted"
            lost.append(row.id)
        row.settled_at = datetime.utcnow()
    if commit:
        await session.commit()
    return lost


async def _told_runs(session: AsyncSession, chat_ids: set[int]) -> dict[tuple[int, str], list[tuple[datetime, str]]]:
    """(chat, background task id) -> when and how each run by that id ended, from the chats' notifications."""
    from database import ChatItem
    if not chat_ids:
        return {}
    found: dict[tuple[int, str], list[tuple[datetime, str]]] = {}
    for chat_id, meta, at in (await session.execute(
        select(ChatItem.chat_id, ChatItem.item_metadata, ChatItem.created_at).where(
            ChatItem.chat_id.in_(chat_ids), ChatItem.item_type == "user_message",
            ChatItem.item_metadata.like('%"background_task"%'))
    )).all():
        try:
            task = json.loads(meta or "{}").get("background_task") or {}
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(task, dict) and task.get("id"):
            found.setdefault((chat_id, str(task["id"])), []).append((at, str(task.get("state") or "")))
    return found
