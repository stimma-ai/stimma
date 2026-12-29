"""The durable input queue for each chat's actor.

Every input (a user message, a steer, an answer, a background notification,
a timer wake, a continuation, or a scoped chat owner's own message) is a ``runtime_inputs`` row, written in the
same transaction as whatever it came with (the user's chat item, the timer's
message...). The actor is signaled after the commit and recovers anything
still queued after a restart.

States: ``queued`` → ``sent`` (handed to the harness in a turn) →
``consumed`` (the harness echoed the input's uuid back) or back to
``queued`` (the turn ended without that evidence; it goes out again once,
the uid keeps it from being delivered twice). ``held`` inputs wait for the
next user message, answer or retry and go out with it: a Stop holds the
chat's queued and sent inputs, and a turn that couldn't start or whose
harness failed holds its own. The state is durable, so a restart doesn't
release what a Stop held. ``dropped`` is for inputs that no longer apply
(the chat was deleted or a queued follow-up was removed); ``recalled`` is for
a queued follow-up pulled back into the user's composer.

Order while paused: only the answer releases a pause; a user message
dismisses the open pause (the card resolves as not answered) and starts the
next turn; notifications and wakes wait until the pause is resolved. Stop
leaves accepted but unconsumed inputs held (they are shown and go out with
the next turn); timer wakes are unchanged by Stop (timers end on their own
through the Stop route). A timer's firing is a ``wake``: the agent's own plan
to keep going, it starts a turn even while a failure holds inputs (they go
out with it), so a long unattended run never goes deaf after one bad turn.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import and_, func, or_, select, update

KINDS = frozenset({"user", "steer", "followup", "answer", "notification", "wake", "continuation", "owner"})


def sort_key(row) -> tuple[int, int]:
    """Effective queue ordering key: explicit position if set, otherwise row id."""
    pos = getattr(row, "position", None)
    return (pos if pos is not None else row.id, row.id)


def is_queued_followup(row) -> bool:
    """True for a follow-up still sitting in the user-editable queue (not yet materialized into a turn)."""
    return row.kind == "followup" and row.source_item_id is None


def is_editable_followup(row) -> bool:
    """True when a follow-up can still be edited, deleted, reordered, steered, or restarted."""
    return (
        row is not None
        and row.deleted_at is None
        and is_queued_followup(row)
        and row.state in ("queued", "held")
    )


def new(chat_id: int, kind: str, input_uid: str, payload: dict[str, Any], *,
        source_item_id: Optional[int] = None, position: Optional[int] = None):
    """A queued input row; the caller adds it to its own transaction."""
    from database import RuntimeInput
    if kind not in KINDS:
        raise ValueError(f"unknown input kind {kind!r}")
    return RuntimeInput(chat_id=chat_id, kind=kind, input_uid=input_uid,
                        payload=json.dumps(payload, default=str), state="queued",
                        source_item_id=source_item_id, position=position)


async def exists(session, chat_id: int, input_uid: str) -> bool:
    from database import RuntimeInput
    return (await session.execute(
        select(RuntimeInput.id).where(RuntimeInput.chat_id == chat_id, RuntimeInput.input_uid == input_uid)
    )).scalar_one_or_none() is not None


async def get_by_uid(session, chat_id: int, input_uid: str):
    from database import RuntimeInput
    return (await session.execute(
        select(RuntimeInput).where(
            RuntimeInput.chat_id == chat_id,
            RuntimeInput.input_uid == input_uid,
            RuntimeInput.deleted_at.is_(None),
        )
    )).scalar_one_or_none()


async def queued(session, chat_id: int, kinds: Optional[Iterable[str]] = None) -> list:
    return await _in_state(session, chat_id, "queued", kinds)


async def held(session, chat_id: int) -> list:
    """Inputs waiting for the next message, answer or retry (after a Stop or a failed start)."""
    return await _in_state(session, chat_id, "held")


async def _in_state(session, chat_id: int, state: str, kinds: Optional[Iterable[str]] = None) -> list:
    from database import RuntimeInput
    query = select(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state == state,
                                       RuntimeInput.deleted_at.is_(None))
    if kinds is not None:
        query = query.where(RuntimeInput.kind.in_(tuple(kinds)))
    return list((await session.execute(
        query.order_by(func.coalesce(RuntimeInput.position, RuntimeInput.id), RuntimeInput.id)
    )).scalars().all())


async def pending_queue(session, chat_id: int) -> list:
    """Pending steers and editable queued follow-ups for this chat (not yet materialized into ChatItems).

    Steers appear first (already heading into the active turn), followed by
    queued/held follow-ups in their effective drain order.
    """
    from database import RuntimeInput
    rows = list((await session.execute(
        select(RuntimeInput).where(
            RuntimeInput.chat_id == chat_id,
            RuntimeInput.deleted_at.is_(None),
            RuntimeInput.source_item_id.is_(None),
            or_(
                and_(RuntimeInput.kind == "steer", RuntimeInput.state.in_(("queued", "sent", "held"))),
                and_(RuntimeInput.kind == "followup", RuntimeInput.state.in_(("queued", "held"))),
            ),
        ).order_by(func.coalesce(RuntimeInput.position, RuntimeInput.id), RuntimeInput.id)
    )).scalars().all())
    steers = [r for r in rows if r.kind == "steer"]
    followups = [r for r in rows if r.kind == "followup"]
    return steers + followups


def serialize_queue_item(row) -> dict[str, Any]:
    """Wire shape for one pending steer or queued follow-up in the chat queue UI."""
    data = payload(row)
    meta = data.get("item_metadata") or {}
    attachments = meta.get("attachments") if isinstance(meta, dict) else None
    if attachments is None:
        attachments = data.get("attachments") or []
    return {
        "id": row.input_uid,
        "text": data.get("message_text") or "",
        "attachments": list(attachments),
        "selected_media_ids": list(data.get("selected_media_ids") or []),
        "artifact_context": data.get("artifact_context"),
        "mode": "steer" if row.kind == "steer" else "queue",
        "steering": row.kind == "steer",
        "editable": is_editable_followup(row),
        "held": row.state == "held",
        "position": row.position if row.position is not None else row.id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def queue_snapshot(session, chat_id: int) -> list[dict[str, Any]]:
    """Serialized pending queue for API responses and WebSocket broadcasts."""
    return [serialize_queue_item(r) for r in await pending_queue(session, chat_id)]


async def input_states(
    session,
    chat_id: int,
    input_uids: Iterable[str],
) -> dict[str, dict[str, Optional[str]]]:
    """Authoritative state (and recall token, if recalled) for each requested input UID.

    Includes soft-deleted rows so callers can distinguish ``recalled`` from
    ``dropped``, ``sent``, ``consumed``, ``queued``, ``held``, or ``missing``.
    """
    from database import RuntimeInput
    uids = list(dict.fromkeys(uid for uid in input_uids if uid))
    if not uids:
        return {}
    rows = (await session.execute(
        select(RuntimeInput).where(
            RuntimeInput.chat_id == chat_id,
            RuntimeInput.input_uid.in_(uids),
        )
    )).scalars().all()
    by_uid = {row.input_uid: row for row in rows}
    result: dict[str, dict[str, Optional[str]]] = {}
    for uid in uids:
        row = by_uid.get(uid)
        if row is None:
            result[uid] = {"state": "missing"}
        else:
            entry: dict[str, Optional[str]] = {"state": row.state}
            if row.state == "recalled":
                token = payload(row).get("_recall_token")
                if isinstance(token, str) and token:
                    entry["recall_token"] = token
            result[uid] = entry
    return result


async def last_id(session, chat_id: int) -> Optional[int]:
    """The newest input of this chat, whatever its state."""
    from database import RuntimeInput
    return (await session.execute(select(func.max(RuntimeInput.id)).where(RuntimeInput.chat_id == chat_id))).scalar()


async def chats_with_queued(session) -> list[int]:
    from database import RuntimeInput
    return sorted(set((await session.execute(
        select(RuntimeInput.chat_id).where(RuntimeInput.state.in_(("queued", "sent")),
                                           RuntimeInput.deleted_at.is_(None))
    )).scalars().all()))


async def mark(session, ids: Iterable[int], state: str, *, generation: Optional[int] = None) -> None:
    from database import RuntimeInput
    ids = list(ids)
    if not ids:
        return
    values: dict[str, Any] = {"state": state}
    if generation is not None:
        values["generation"] = generation
    if state == "consumed":
        values["consumed_at"] = datetime.utcnow()
    await session.execute(update(RuntimeInput).where(RuntimeInput.id.in_(ids)).values(**values))
    await session.commit()


async def requeue_unconsumed(session, chat_id: int, *, to: str = "queued") -> int:
    """Inputs sent in a turn that ended without proof they were taken in go out again (``held``: once released)."""
    from database import RuntimeInput
    result = await session.execute(
        update(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state == "sent",
                                   RuntimeInput.deleted_at.is_(None)).values(state=to)
    )
    await session.commit()
    return result.rowcount or 0


async def hold(session, chat_id: int, ids: Optional[Iterable[int]] = None, *, retake: bool = False,
               exclude_followups: bool = False) -> None:
    """Hold the chat's queued and sent inputs (or just ``ids``) until the next message, answer or retry.

    ``retake``: consumed ones too (a turn that ended before doing anything
    with them). ``exclude_followups``: leave unmaterialized user follow-ups
    queued (used by restart so existing queued items drain after the restart
    turn). The caller commits: a Stop holds them in the transaction that
    records it.
    """
    from database import RuntimeInput
    states = ("queued", "sent", "consumed") if retake else ("queued", "sent")
    query = update(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state.in_(states),
                                       RuntimeInput.deleted_at.is_(None))
    if exclude_followups:
        query = query.where(or_(RuntimeInput.kind != "followup", RuntimeInput.source_item_id.is_not(None)))
    if ids is not None:
        ids = list(ids)
        if not ids:
            return
        query = query.where(RuntimeInput.id.in_(ids))
    await session.execute(query.values(state="held").execution_options(synchronize_session=False))


async def release(session, ids: Iterable[int]) -> int:
    """Held inputs go back in the queue (a retry). Returns how many were still held."""
    from database import RuntimeInput
    ids = list(ids)
    if not ids:
        return 0
    result = await session.execute(update(RuntimeInput).where(RuntimeInput.id.in_(ids), RuntimeInput.state == "held")
                                   .values(state="queued"))
    await session.commit()
    return result.rowcount or 0


async def requeue_all_sent(session) -> None:
    """After a restart no turn is running: whatever was sent and not taken in goes out again."""
    from database import RuntimeInput
    await session.execute(update(RuntimeInput).where(RuntimeInput.state == "sent", RuntimeInput.deleted_at.is_(None))
                          .values(state="queued"))
    await session.commit()


async def drop_chat(session, chat_id: int) -> None:
    from database import RuntimeInput
    await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == chat_id,
                                                     RuntimeInput.state.in_(("queued", "sent", "held")))
                          .values(state="dropped", deleted_at=datetime.utcnow()))


async def drop_from(session, chat_id: int, item_id: int, since: Optional[datetime]) -> list[str]:
    """Inputs that belong to chat items being deleted from ``item_id`` on don't go out.

    An input tied to an item in the range, or with no item and written at or after
    ``since`` (the earliest deleted item; e.g. a steer held by a Stop and never
    shown), is dropped. Unmaterialized queued follow-ups are pending composer
    messages and survive transcript edits/replays. The caller commits, with the
    deletion. Returns the dropped steers' ids, for the client still showing them
    as pending.
    """
    from database import RuntimeInput
    in_range = RuntimeInput.source_item_id >= item_id
    if since is not None:
        in_range = or_(
            in_range,
            and_(
                RuntimeInput.source_item_id.is_(None),
                RuntimeInput.kind != "followup",
                RuntimeInput.created_at >= since,
            ),
        )
    where = (RuntimeInput.chat_id == chat_id, RuntimeInput.state.in_(("queued", "sent", "held")),
             RuntimeInput.deleted_at.is_(None), in_range)
    steers = list((await session.execute(
        select(RuntimeInput.input_uid).where(*where, RuntimeInput.kind == "steer"))).scalars().all())
    await session.execute(
        update(RuntimeInput)
        .where(*where)
        .values(state="dropped", deleted_at=datetime.utcnow())
        .execution_options(synchronize_session=False)
    )
    return steers


_queue_versions: dict[tuple[str, int], int] = {}


def _queue_version_key(chat_id: int, profile_id: Optional[str] = None) -> tuple[str, int]:
    if profile_id is None:
        from core.profile_context import get_current_profile
        profile_id = get_current_profile()
    return (profile_id, chat_id)


def bump_queue_version(chat_id: int, profile_id: Optional[str] = None) -> int:
    """Advance and return this chat's monotonic queue snapshot version."""
    key = _queue_version_key(chat_id, profile_id)
    nxt = _queue_versions.get(key, 0) + 1
    _queue_versions[key] = nxt
    return nxt


def current_queue_version(chat_id: int, profile_id: Optional[str] = None) -> int:
    """Return this chat's latest queue snapshot version without advancing it."""
    return _queue_versions.get(_queue_version_key(chat_id, profile_id), 0)


def payload(row) -> dict:
    try:
        data = json.loads(row.payload or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def drop_agent_inputs(session, chat_id: int):
    """Stop discards undelivered agent work. A later human message mustn't replay it."""
    from database import RuntimeInput
    await session.execute(update(RuntimeInput).where(
        RuntimeInput.chat_id == chat_id, RuntimeInput.state == "held",
        or_(RuntimeInput.input_uid.startswith("assignment-"), RuntimeInput.input_uid.startswith("agent-"))
    ).values(state="dropped"))
