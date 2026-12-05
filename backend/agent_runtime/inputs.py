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
(the chat was deleted).

Order while paused: only the answer releases a pause; a user message
dismisses the open pause (the card resolves as not answered) and starts the
next turn; notifications and wakes wait until the pause is resolved. Stop
leaves accepted but unconsumed inputs held (they are shown and go out with
the next turn); timer wakes are unchanged by Stop (timers end on their own
through the Stop route).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select, update

KINDS = frozenset({"user", "steer", "answer", "notification", "wake", "continuation", "owner"})


def new(chat_id: int, kind: str, input_uid: str, payload: dict[str, Any], *,
        source_item_id: Optional[int] = None):
    """A queued input row; the caller adds it to its own transaction."""
    from database import RuntimeInput
    if kind not in KINDS:
        raise ValueError(f"unknown input kind {kind!r}")
    return RuntimeInput(chat_id=chat_id, kind=kind, input_uid=input_uid,
                        payload=json.dumps(payload, default=str), state="queued",
                        source_item_id=source_item_id)


async def exists(session, chat_id: int, input_uid: str) -> bool:
    from database import RuntimeInput
    return (await session.execute(
        select(RuntimeInput.id).where(RuntimeInput.chat_id == chat_id, RuntimeInput.input_uid == input_uid)
    )).scalar_one_or_none() is not None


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
    return list((await session.execute(query.order_by(RuntimeInput.id))).scalars().all())


async def last_id(session, chat_id: int) -> Optional[int]:
    """The newest input of this chat, whatever its state."""
    from sqlalchemy import func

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


async def hold(session, chat_id: int, ids: Optional[Iterable[int]] = None, *, retake: bool = False) -> None:
    """Hold the chat's queued and sent inputs (or just ``ids``) until the next message, answer or retry.

    ``retake``: consumed ones too (a turn that ended before doing anything
    with them). The caller commits: a Stop holds them in the transaction that
    records it.
    """
    from database import RuntimeInput
    states = ("queued", "sent", "consumed") if retake else ("queued", "sent")
    query = update(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state.in_(states),
                                       RuntimeInput.deleted_at.is_(None))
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
    shown), is dropped. The caller commits, with the deletion. Returns the
    dropped steers' ids, for the client still showing them as pending.
    """
    from sqlalchemy import and_, or_
    from database import RuntimeInput
    in_range = RuntimeInput.source_item_id >= item_id
    if since is not None:
        in_range = or_(in_range, and_(RuntimeInput.source_item_id.is_(None), RuntimeInput.created_at >= since))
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


def payload(row) -> dict:
    try:
        data = json.loads(row.payload or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
