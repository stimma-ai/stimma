"""A durable intent for each generation a runtime job submits.

One tool call (a ``run_code`` that generates four images) can submit several
paid generations. Before each one reaches the generation queue, an intent
row is committed; the queue job then carries the intent id in its
parameters, written in the same commit as the job row, so the queue can't
run a job the ledger doesn't know about.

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

from sqlalchemy import func, select

from core.logging import get_logger

log = get_logger(__name__)

PARAM = "_runtime_intent"
RESTART_ERROR = "Interrupted by server restart"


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


async def after_submit(intent_id: Optional[str], generation_job_id: int) -> None:
    if not intent_id:
        return
    context = current_job.get()
    if context is None:
        return
    from database import RuntimeIntent
    from database_registry import get_database_registry

    db = get_database_registry().get_database(context.profile_id)
    async with db.async_session_maker() as session:
        row = (await session.execute(select(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id))).scalar_one()
        row.generation_job_id = generation_job_id
        row.state = "submitted"
        await session.commit()


def _state_for(job) -> Optional[str]:
    """The intent state a generation job's state means; None while the queue still owns it."""
    if job.status == "completed":
        return "done"
    if job.status == "failed" and (job.error or "").startswith(RESTART_ERROR):
        return "outcome_unknown"
    if job.status in ("failed", "cancelled"):
        return "failed"
    return None


async def reconcile(session, chat_id: Optional[int] = None) -> list:
    """Settle open intents against the generation queue. Returns the intents whose outcome is unknown.

    Runs after the queue's own restart recovery. Never resubmits anything.
    """
    from database import GenerationJob, RuntimeIntent

    query = select(RuntimeIntent).where(RuntimeIntent.state.in_(("submitting", "submitted")),
                                        RuntimeIntent.deleted_at.is_(None))
    if chat_id is not None:
        query = query.where(RuntimeIntent.chat_id == chat_id)
    unknown = []
    for intent in (await session.execute(query)).scalars().all():
        job = None
        if intent.generation_job_id is not None:
            job = await session.get(GenerationJob, intent.generation_job_id)
        if job is None:
            # The job row carries the intent in its parameters (same commit as the row).
            job = (await session.execute(
                select(GenerationJob).where(
                    func.json_extract(GenerationJob.parameters, f"$.{PARAM}") == intent.intent_id)
            )).scalars().first()
        if job is None:
            # Never created, or created and since purged: only the second costs anything.
            intent.state = "outcome_unknown" if intent.generation_job_id is not None else "not_submitted"
        else:
            intent.generation_job_id = job.id
            state = _state_for(job)
            if state is None:
                continue
            intent.state = state
        intent.settled_at = datetime.utcnow()
        if intent.state == "outcome_unknown":
            unknown.append(intent)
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

