"""The chat a video opens in to be edited.

"Edit" on a video, wherever it is shown, opens a chat with the video in its side panel: the one it
was made or last worked on in, with its history. When there is none any more, a new one opens. Until
the person does something there (sends a message, changes the video, saves a version) that chat is only
a way of looking: it carries a scope, so it appears in no list, and it ends by itself like the other
scoped chats when nobody comes back to it. The first thing done turns it into an ordinary chat.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.profile_context import get_current_profile
from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, MediaOwner

KIND = "video_edit"
FALLBACK_NAME = "Video edit"


def _staged_revision(item: ChatItem | None) -> int | None:
    try:
        return json.loads(item.item_metadata)["display_data"]["artifact"]["revision_id"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def video_item(chat: Chat, asset: Asset, revision: AssetRevision, media: MediaItem) -> ChatItem:
    """The video in the transcript, on the person's side; its chat opens with it in the side panel."""
    return ChatItem(
        chat_id=chat.id, item_type="media_display", media_id=media.id, media_ids=json.dumps([media.id]),
        asset_id=asset.id, asset_ids=json.dumps([asset.id]), show_role="final",
        item_metadata=json.dumps({"display_data": {
            "title": None,
            "status": "complete",
            "rows": [{
                "id": f"show_{uuid.uuid4().hex[:8]}",
                "input": {"type": "output_only"},
                "output": {"status": "complete", "media_id": media.id, "file_format": media.file_format,
                           "asset_id": asset.id},
            }],
            "artifact": {"asset_id": asset.id, "revision_id": revision.id, "revision_number": revision.revision_number,
                         "note": revision.note, "title": asset.title, "by": "user"},
        }}),
    )


async def own_chat(session: AsyncSession, asset_id: int) -> int | None:
    """The person's chat this video was last worked on in, else the one its clip was made in."""
    ordinary = (Chat.deleted_at.is_(None), Chat.scope_kind.is_(None), Chat.flow_id.is_(None))
    worked_on = await session.scalar(
        select(Chat.id).join(ChatItem, ChatItem.chat_id == Chat.id)
        .where(ChatItem.item_type == "media_display", ChatItem.asset_id == asset_id, *ordinary)
        .order_by(ChatItem.id.desc()).limit(1))
    if worked_on is not None:
        return int(worked_on)
    versions = select(AssetRevision.primary_media_id).where(
        AssetRevision.asset_id == asset_id, AssetRevision.deleted_at.is_(None))
    makers = [int(r) for r in await session.scalars(select(MediaOwner.root_id).where(
        MediaOwner.root_kind == "chat", MediaOwner.media_id.in_(versions), MediaOwner.deleted_at.is_(None),
    ).order_by(MediaOwner.id)) if str(r).isdigit()]
    for chat_id in dict.fromkeys(makers):
        if await session.scalar(select(Chat.id).where(Chat.id == chat_id, *ordinary)) is not None:
            return chat_id
    return None


async def open_chat(session: AsyncSession, asset_id: int, *, project_id: int | None = None) -> int:
    """The unused chat already open on this video, or a new one showing its current version."""
    asset = await session.get(Asset, int(asset_id))
    revision = await session.get(AssetRevision, asset.current_revision_id) if asset is not None else None
    media = await session.get(MediaItem, revision.primary_media_id) if revision is not None else None
    if asset is None or asset.deleted_at is not None or media is None or media.deleted_at is not None:
        raise LookupError("Video not found")

    now = datetime.utcnow()
    for chat in (await session.execute(select(Chat).where(
            Chat.scope_kind == KIND, Chat.scope_key == str(asset.id), Chat.deleted_at.is_(None),
    ).order_by(Chat.id.desc()))).scalars().all():
        shown = await session.scalar(select(ChatItem).where(ChatItem.chat_id == chat.id).order_by(ChatItem.id).limit(1))
        if _staged_revision(shown) == revision.id and chat.project_id == project_id:
            chat.scope_touched_at = now
            await session.commit()
            return int(chat.id)

    chat = Chat(
        name="", project_id=project_id, throttle="off", scope_kind=KIND, scope_key=str(asset.id), scope_touched_at=now,
        generation_settings=json.dumps({"generator": None, "model": None, "parameters": {}, "locked": [], "loras": []}),
    )
    session.add(chat)
    await session.flush()
    session.add(video_item(chat, asset, revision, media))
    await session.commit()
    return int(chat.id)


async def keep(session: AsyncSession, chat: Chat | None, *, name: bool = False) -> bool:
    """Make an unused editing chat an ordinary one. True when ``chat`` was one.

    ``name`` names it after its video; without it the first message names it, as in any chat.
    """
    from utils.websocket import ws_manager

    if chat is None or chat.scope_kind != KIND or chat.deleted_at is not None:
        return False
    if name and not chat.name:
        asset = await session.get(Asset, int(chat.scope_key))
        chat.name = (asset.title if asset is not None else None) or FALLBACK_NAME
    chat.scope_kind = chat.scope_key = chat.scope_state = chat.scope_touched_at = None
    chat.updated_at = datetime.utcnow()
    await session.commit()
    await session.refresh(chat)
    for event in ("chat_created", "chat_updated"):  # it joins the lists, and its open tab takes the name
        await ws_manager.broadcast(event, {"chat_id": chat.id, "chat": chat.to_dict()}, profile_id=get_current_profile())
    return True


async def keep_for_asset(session: AsyncSession, asset_id: int) -> None:
    """A change by hand counts as using the chat the video is open in."""
    chat = await session.scalar(select(Chat).where(
        Chat.scope_kind == KIND, Chat.scope_key == str(int(asset_id)), Chat.deleted_at.is_(None),
    ).order_by(Chat.scope_touched_at.desc()).limit(1))
    await keep(session, chat, name=True)
