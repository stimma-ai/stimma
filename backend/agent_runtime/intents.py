"""A durable intent for each generation a runtime job submits.

One tool call (a ``run_code`` that generates four images) can submit several
paid generations. Before each one reaches the generation queue, an intent
row is committed; the queue job then carries the intent id in its
parameters, written in the same commit as the job row, so the queue can't
run a job the ledger doesn't know about.

The queue creates the job only in a transaction that claims the intent
(:func:`admit_job`), and links the job to it there. A hard Stop fences the
stopped jobs' intents first (``cancelling``), so the queue refuses any job
not yet created, then cancels at the queue every job already created, even
one whose ``submit_job`` hasn't returned to the tool yet; an intent is
``cancelled`` once the queue confirms (:func:`cancel_for_stop`).

After a restart, :func:`reconcile` matches each open intent to what the
queue did: a job that finished is ``done``, one that failed before it ran is
``failed``, one that was never created is ``not_submitted``, and one that was
running when the process died (the provider may have charged for it) is
``outcome_unknown``. Nothing is resubmitted automatically; outcome-unknown
intents are listed to the model and the user, who decide.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select, update

from core.logging import get_logger

log = get_logger(__name__)

PARAM = "_runtime_intent"
RESTART_ERROR = "Interrupted by server restart"
STOP_ERROR = "Stopped by the user"
OPEN = ("submitting", "submitted")


class IntentCancelled(RuntimeError):
    """The queue refused a generation: a Stop canceled its intent before the job was created."""


@dataclass(frozen=True)
class JobContext:
    profile_id: str
    chat_id: int
    job_id: int


# Set by dispatch while a runtime job's tool runs; inherited by the tasks it starts.
current_job: ContextVar[Optional[JobContext]] = ContextVar("runtime_current_job", default=None)


async def before_submit(parameters: dict) -> Optional[str]:
    """Commit an intent for the generation about to be submitted; tag its parameters. None outside the runtime."""
    context = current_job.get()
    if context is None:
        return None
    from database import RuntimeIntent
    from database_registry import get_database_registry

    intent_id = f"gen-{uuid.uuid4().hex}"
    db = get_database_registry().get_database(context.profile_id)
    async with db.async_session_maker() as session:
        session.add(RuntimeIntent(chat_id=context.chat_id, job_id=context.job_id, intent_id=intent_id,
                                  state="submitting"))
        await session.commit()
    parameters[PARAM] = intent_id
    return intent_id


async def admit_job(session, parameters: dict, job) -> None:
    """In the queue's transaction that creates ``job``: claim its intent and link the two.

    Raises :class:`IntentCancelled` when a Stop got to the intent first, so
    the job is never created. A job without an intent is untouched.
    """
    intent_id = (parameters or {}).get(PARAM)
    if not intent_id:
        return
    from database import RuntimeIntent

    await session.flush()  # the job's id
    claimed = await session.execute(
        update(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id, RuntimeIntent.state.in_(OPEN))
        .values(state="submitted", generation_job_id=job.id).execution_options(synchronize_session=False))
    if claimed.rowcount:
        return
    state = (await session.execute(select(RuntimeIntent.state).where(RuntimeIntent.intent_id == intent_id))).scalar()
    if state in ("cancelling", "cancelled"):
        raise IntentCancelled(intent_id)


async def after_submit(intent_id: Optional[str], generation_job_id: int) -> None:
    """The queue returned the job's id (it already linked it; this covers a queue that didn't)."""
    if not intent_id:
        return
    context = current_job.get()
    if context is None:
        return
    from database import RuntimeIntent
    from database_registry import get_database_registry

    db = get_database_registry().get_database(context.profile_id)
    async with db.async_session_maker() as session:
        await session.execute(
            update(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id, RuntimeIntent.state.in_(OPEN))
            .values(state="submitted", generation_job_id=generation_job_id))
        await session.commit()


async def settle(intent_id: Optional[str]) -> None:
    """The tool saw its job end: the intent takes the job's outcome now, not at the next restart.

    Left open, an intent is only settled by :func:`reconcile` at startup, and
    by then a failed job may have been purged, which reads as a generation
    whose outcome is unknown. A Stop's fenced intents are left to
    :func:`cancel_for_stop`.
    """
    if not intent_id:
        return
    context = current_job.get()
    if context is None:
        return
    from database import RuntimeIntent
    from database_registry import get_database_registry

    db = get_database_registry().get_database(context.profile_id)
    async with db.async_session_maker() as session:
        intent = (await session.execute(select(RuntimeIntent).where(
            RuntimeIntent.intent_id == intent_id, RuntimeIntent.state.in_(OPEN)))).scalar_one_or_none()
        if intent is None:
            return
        job = await _job_for(session, intent)
        state = _state_for(job) if job is not None else None
        if state is None:
            return
        # Only while still open: a Stop that fenced it meanwhile (``cancelling``) settles it itself.
        await session.execute(
            update(RuntimeIntent).where(RuntimeIntent.id == intent.id, RuntimeIntent.state.in_(OPEN))
            .values(state=state, generation_job_id=job.id, settled_at=datetime.utcnow())
            .execution_options(synchronize_session=False))
        await session.commit()


async def fence_for_stop(session, job_ids: list[int]) -> list[str]:
    """Hard Stop, first step: the stopped jobs' open intents become ``cancelling``. Returns their ids.

    From this commit on, the queue refuses to create a job for any of them.
    The caller commits.
    """
    from database import RuntimeIntent

    if not job_ids:
        return []
    rows = (await session.execute(select(RuntimeIntent).where(
        RuntimeIntent.job_id.in_(job_ids), RuntimeIntent.state.in_(OPEN),
        RuntimeIntent.deleted_at.is_(None)))).scalars().all()
    for row in rows:
        row.state = "cancelling"
    return [row.intent_id for row in rows]


async def cancel_for_stop(profile_id: str, intent_ids: list[str], *, queue=None) -> dict[str, str]:
    """Hard Stop, second step: cancel each fenced intent's job at the queue. Returns intent -> new state.

    An intent is ``cancelled`` only once the queue confirms; a job that had
    already finished keeps what it did (``done``/``failed``). An intent whose
    job was never created is ``cancelled`` too: the fence keeps the queue from
    creating it now.
    """
    if not intent_ids:
        return {}
    from database import GenerationJob, RuntimeIntent
    from database_registry import get_database_registry

    if queue is None:
        from generation_queue import get_generation_queue
        queue = get_generation_queue()
    db = get_database_registry().get_database(profile_id)
    settled: dict[str, str] = {}
    for intent_id in intent_ids:
        async with db.async_session_maker() as session:
            intent = (await session.execute(
                select(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id))).scalar_one_or_none()
            if intent is None or intent.state != "cancelling":
                continue
            job = await _job_for(session, intent)
            job_id = job.id if job is not None else None
        state = "cancelled"
        if job_id is not None:
            try:
                confirmed = await queue.cancel_job(job_id, profile_id=profile_id, error=STOP_ERROR)
            except Exception:  # noqa: BLE001 - left cancelling; reconcile settles it later
                log.exception("couldn't cancel a stopped generation", job=job_id)
                continue
            if not confirmed:
                # Already settled (finished, failed, or canceled by the tool itself).
                async with db.async_session_maker() as session:
                    finished = await session.get(GenerationJob, job_id)
                    state = (_state_for(finished) if finished is not None else None) or "cancelling"
                    if finished is not None and finished.status == "cancelled":
                        state = "cancelled"
        if state == "cancelling":
            continue
        async with db.async_session_maker() as session:
            await session.execute(update(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id).values(
                state=state, generation_job_id=job_id, settled_at=datetime.utcnow()))
            await session.commit()
        settled[intent_id] = state
    return settled


async def cancel_stopped(session, profile_id: str, *, queue=None) -> list[str]:
    """At startup, before the generation queue's workers run: a hard Stop's generations stay stopped.

    The process may have died after a Stop fenced its intents and before the
    queue confirmed each cancel (intents left ``cancelling``). Open intents of
    a job a Stop decided to kill count too. Each one is fenced, and its job
    still waiting in the queue is canceled there, so no worker dispatches it;
    :func:`reconcile` then settles them. Returns the intent ids.
    """
    from database import RuntimeIntent, RuntimeJob

    killed = select(RuntimeJob.id).where(RuntimeJob.decision == "kill")
    rows = (await session.execute(select(RuntimeIntent).where(
        RuntimeIntent.deleted_at.is_(None),
        (RuntimeIntent.state == "cancelling")
        | (RuntimeIntent.state.in_(OPEN) & RuntimeIntent.job_id.in_(killed))))).scalars().all()
    if not rows:
        return []
    for row in rows:
        row.state = "cancelling"
    await session.commit()
    if queue is None:
        from generation_queue import get_generation_queue
        queue = get_generation_queue()
    for row in rows:
        job = await _job_for(session, row)
        if job is None or job.status not in ("queued", "assigned", "processing"):
            continue
        try:
            await queue.cancel_job(job.id, profile_id=profile_id, error=STOP_ERROR)
        except Exception:  # noqa: BLE001 - reconcile still settles the intent from the job's state
            log.exception("couldn't cancel a stopped generation at startup", job=job.id)
    return [row.intent_id for row in rows]


async def _job_for(session, intent):
    from database import GenerationJob

    if intent.generation_job_id is not None:
        job = await session.get(GenerationJob, intent.generation_job_id)
        if job is not None:
            return job
    # The job row carries the intent in its parameters (same commit as the row).
    return (await session.execute(
        select(GenerationJob).where(func.json_extract(GenerationJob.parameters, f"$.{PARAM}") == intent.intent_id)
    )).scalars().first()


def _state_for(job) -> Optional[str]:
    """The intent state a generation job's state means; None while the queue still owns it."""
    if job.status == "completed":
        return "done"
    if job.status == "failed" and (job.error or "").startswith(RESTART_ERROR):
        return "outcome_unknown"
    if job.status in ("failed", "cancelled"):
        return "failed"
    return None


async def reconcile(session, chat_id: Optional[int] = None, *, commit: bool = True) -> list:
    """Settle open intents against the generation queue. Returns the intents whose outcome is unknown.

    Runs after the queue's own restart recovery. Never resubmits anything.
    """
    from database import GenerationJob, RuntimeIntent

    query = select(RuntimeIntent).where(RuntimeIntent.state.in_((*OPEN, "cancelling")),
                                        RuntimeIntent.deleted_at.is_(None))
    if chat_id is not None:
        query = query.where(RuntimeIntent.chat_id == chat_id)
    unknown = []
    for intent in (await session.execute(query)).scalars().all():
        job = await _job_for(session, intent)
        if job is None:
            # Never created, or created and since purged: only the second costs anything.
            intent.state = "outcome_unknown" if intent.generation_job_id is not None else (
                "cancelled" if intent.state == "cancelling" else "not_submitted")
        else:
            intent.generation_job_id = job.id
            state = "cancelled" if (intent.state == "cancelling" and job.status == "cancelled") else _state_for(job)
            if state is None:
                continue
            intent.state = state
        intent.settled_at = datetime.utcnow()
        if intent.state == "outcome_unknown":
            unknown.append(intent)
    if commit:
        await session.commit()
    return unknown


async def outcome_unknown(session, chat_id: int) -> list:
    from database import RuntimeIntent
    return list((await session.execute(
        select(RuntimeIntent).where(RuntimeIntent.chat_id == chat_id, RuntimeIntent.state == "outcome_unknown",
                                    RuntimeIntent.deleted_at.is_(None))
    )).scalars().all())


def describe_unknown(intents: list) -> str:
    if not intents:
        return ""
    ids = ", ".join(str(i.generation_job_id or "?") for i in intents)
    return (f"{len(intents)} generation(s) were running when Stimma restarted (generation jobs {ids}); "
            "whether they finished or were charged is unknown. Don't submit them again on your own: "
            "tell the user and ask before retrying.")
