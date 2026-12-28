"""Which chats are waiting for the user to answer a card.

The cards come from several places (a chat's own pause, a call parked inside
running code, a pause saved by an earlier version) and end in more (answered,
stopped, timed out, deleted). So nothing here is tracked: ``broadcast`` in
utils/websocket.py calls :func:`schedule_broadcast` for any event that can
change the answer, and every client gets the whole list read afresh. The chat
item events themselves reach only views of that chat.
"""
import asyncio
from typing import Optional

from sqlalchemy import func, or_, select

from core.logging import get_logger
from core.profile_context import ProfileScope, get_current_profile

log = get_logger(__name__)

# Lets a burst (a deletion, an answer and what it releases) settle first.
DEBOUNCE_SECONDS = 0.1

_scheduled: dict[str, asyncio.Task] = {}


def changes_waiting(event: str, data: dict) -> bool:
    if event in ("chat_item_created", "chat_item_updated"):
        item = data.get("item")
        return isinstance(item, dict) and item.get("item_type") in ("hitl_request", "hitl_response")
    return event in ("chat_item_deleted", "chat_deleted", "chat_restored")


async def waiting_chat_ids(session) -> list[int]:
    """The current profile's chats with a card only the user can answer."""
    from agent.v2.tool_permission_gate import chats_waiting_in_code
    from database import Chat, ChatItem, RuntimePause

    paused = select(RuntimePause.chat_id).where(RuntimePause.state == "open", RuntimePause.deleted_at.is_(None))

    def newest(item_type):
        return select(func.coalesce(func.max(ChatItem.id), 0)).where(
            ChatItem.chat_id == Chat.id, ChatItem.item_type == item_type).correlate(Chat).scalar_subquery()

    # The saved resume point outlives the answer until the turn picks it up.
    saved = Chat.generation_settings.contains('"_v2_pending"') | Chat.generation_settings.contains('"_v2_ask_pending"')
    return list((await session.scalars(select(Chat.id).where(Chat.deleted_at.is_(None), or_(
        Chat.id.in_(paused),
        Chat.id.in_(chats_waiting_in_code()),
        saved & (newest("hitl_request") > newest("hitl_response")),
    )).order_by(Chat.id))).all())


async def _broadcast_soon(profile_id: str) -> None:
    from database_registry import get_database_registry
    from utils.websocket import ws_manager

    await asyncio.sleep(DEBOUNCE_SECONDS)
    # A change from here on needs a read of its own.
    _scheduled.pop(profile_id, None)
    try:
        with ProfileScope(profile_id):
            async with get_database_registry().get_database(profile_id).async_session_maker() as session:
                chat_ids = await waiting_chat_ids(session)
            await ws_manager.broadcast("chats_waiting", {"chat_ids": chat_ids})
    except Exception as e:
        log.warning(f"chats_waiting broadcast failed: {type(e).__name__}: {e}")


def schedule_broadcast(profile_id: Optional[str] = None) -> None:
    try:
        loop = asyncio.get_running_loop()
        profile_id = profile_id or get_current_profile()
    except Exception:
        return  # a worker thread, or no profile
    task = _scheduled.get(profile_id)
    if task is None or task.done():
        _scheduled[profile_id] = loop.create_task(_broadcast_soon(profile_id))
