"""Retention for agent drafts and the implicit workspace inputs of generation jobs."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from uuid import uuid4

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from asset_service import acquire_media_owner
from database import Chat, MediaItem, MediaOwner
from delete_operations import queue_released_media

_call = ContextVar("agent_input_call", default=None)


async def retain_chat_draft(session, media_id, chat_id):
    # Creation already holds the SQLite writer lock. A concurrent chat purge
    # either sees this edge or has already removed the chat.
    if chat_id is None or await session.scalar(select(Chat.id).where(Chat.id == chat_id)) is None:
        await session.rollback()
        raise ValueError("Agent draft requires an existing chat")
    await acquire_media_owner(session, media_id=media_id, root_kind="chat",
                              root_id=chat_id, role="intermediate",
                              idempotency_key=f"chat:{chat_id}:media:{media_id}:intermediate")


@asynccontextmanager
async def input_call():
    """Hold inputs across prompt preparation, including exceptions before submission."""
    call = {"id": uuid4().hex, "bind": None}
    token = _call.set(call)
    try:
        yield
    finally:
        _call.reset(token)
        if call["bind"] is not None:
            async with async_sessionmaker(call["bind"])() as session:
                await release_inputs(session, MediaOwner.root_kind == "agent_input_call",
                                     MediaOwner.root_id == call["id"])
                await session.commit()


async def retain_call_input(session, media_id):
    call = _call.get()
    if call is not None:
        call["bind"] = session.bind
    await acquire_media_owner(session, media_id=media_id, root_kind="agent_input_call",
                              root_id=call["id"] if call else uuid4().hex, role="input")


def _implicit_ids(ids):
    meta = case((func.json_valid(MediaItem.generation_metadata), MediaItem.generation_metadata))
    return select(MediaItem.id).where(
        MediaItem.id.in_(ids), func.json_extract(meta, "$.source") == "agent_v2_tool_input"
    )


async def retain_resolved_inputs(session, parameters, schema=None):
    """Protect explicit IDs just like imported paths while the prompt is prepared."""
    from utils.background_tasks import generation_input_media_ids
    ids = generation_input_media_ids(parameters, schema=schema, include_inspiration=False)
    if not ids:
        return
    async with async_sessionmaker(session.bind)() as own:
        implicit = list(await own.scalars(_implicit_ids(ids)))
        if implicit:
            # A last-owner release can win between lookup and reservation.
            # Read availability under the writer lock before acquiring the lease.
            await own.execute(update(MediaItem).where(MediaItem.id == -1).values(id=MediaItem.id))
            for mid in implicit:
                await retain_call_input(own, mid)
            await own.commit()


async def retain_job_inputs(session, job_id, ids):
    # The job insert holds the writer lock.
    for media_id in await session.scalars(_implicit_ids(ids)):
        await acquire_media_owner(session, media_id=media_id, root_kind="agent_input_job",
                                  root_id=job_id, role="input")


async def transfer_job_inputs(session, job_id, output_ids):
    """Convert accepted job dependencies to one edge per surviving output,
    including ephemeral outputs that deliberately omit ordinary lineage."""
    ids = list(await session.scalars(delete(MediaOwner).where(
        MediaOwner.root_kind == "agent_input_job", MediaOwner.root_id == str(job_id),
    ).returning(MediaOwner.media_id)))
    for media_id in ids:
        for result_id in output_ids:
            if media_id != result_id:
                await acquire_media_owner(session, media_id=media_id, root_kind="agent_input_result",
                                          root_id=result_id, role="input", allow_deleted=True)


async def release_inputs(session, *conditions):
    ids = set(await session.scalars(delete(MediaOwner).where(*conditions).returning(MediaOwner.media_id)))
    await queue_released_media(session, ids)


async def collect_settled_inputs(session, *, startup=False):
    """Recover from process loss or any job/result deletion path. Job failures
    remain retryable until their parameters are scrubbed or the row expires."""
    if startup:
        await release_inputs(session, MediaOwner.root_kind == "agent_input_call")
    await release_inputs(session, MediaOwner.root_kind == "agent_input_job", text("""
        NOT EXISTS (SELECT 1 FROM generation_jobs j WHERE j.id = media_owners.root_id
            AND j.status != 'completed' AND CASE WHEN json_valid(j.parameters)
                THEN COALESCE(json_extract(j.parameters, '$._scrubbed'), 0) = 0 ELSE 1 END)
    """))
    # The worker removes a delete item only after successful unlink. Its
    # retained manifest covers the gap after logical deletion, including retries.
    await release_inputs(session, MediaOwner.root_kind.in_(("agent_input_result", "legacy_editor_source")), text("""
        NOT EXISTS (SELECT 1 FROM media_items m WHERE m.id = media_owners.root_id)
        AND (media_owners.root_kind != 'legacy_editor_source' OR NOT EXISTS (
            SELECT 1 FROM delete_operation_items item WHERE item.media_id = media_owners.root_id
        ))
    """))
