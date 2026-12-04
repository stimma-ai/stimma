"""The durable input queue for each chat's actor.

Every input (a user message, a steer, an answer, a background notification,
a timer wake, a continuation) is a ``runtime_inputs`` row, written in the
same transaction as whatever it came with (the user's chat item, the timer's
message...). The actor is signaled after the commit and recovers anything
still queued after a restart.

States: ``queued`` → ``sent`` (handed to the harness in a turn) →
``consumed`` (the harness echoed the input's uuid back) or back to
``queued`` (the turn ended without that evidence; it goes out again once,
the uid keeps it from being delivered twice). ``dropped`` is for inputs that
no longer apply (the chat was deleted).

Order while paused: only the answer releases a pause; a user message
dismisses the open pause (the card resolves as not answered) and starts the
next turn; notifications and wakes wait until the pause is resolved. Stop
leaves accepted but unconsumed inputs queued (they are shown and go out with
the next turn); timer wakes are unchanged by Stop (timers end on their own
through the Stop route).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select, update

KINDS = frozenset({"user", "steer", "answer", "notification", "wake", "continuation"})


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
    from database import RuntimeInput
    query = select(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state == "queued",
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


async def requeue_unconsumed(session, chat_id: int) -> int:
    """Inputs sent in a turn that ended without proof they were taken in go out again."""
    from database import RuntimeInput
    result = await session.execute(
        update(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.state == "sent",
                                   RuntimeInput.deleted_at.is_(None)).values(state="queued")
    )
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
                                                     RuntimeInput.state.in_(("queued", "sent")))
                          .values(state="dropped", deleted_at=datetime.utcnow()))


def payload(row) -> dict:
    try:
        data = json.loads(row.payload or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
