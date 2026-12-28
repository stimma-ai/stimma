"""Home screen read model.

Home shows a few "Jump back in" cards: the most recently updated collections,
flows, and chats in the current scope, each with a little cover artwork.
This endpoint selects those cards on the server and returns only what they
draw, so the response stays the same size however large the collections, flows,
and chats behind them grow. Clients on older servers fall back to the
general list and detail endpoints.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional, Union

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import desc, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from collection_service import collection_asset_count_column, collection_preview_items, collection_summaries_query
from core.dependencies import get_db_session
from database import Asset, AssetRevision, Collection, Chat, ChatItem, Flow, MediaItem
from project_service import PROJECT_NONE, parse_project_filter
from routes.chats import ChatPreview, build_chat_previews
from routes.flows import _serialize as serialize_flow, flow_output_media_ids

router = APIRouter(prefix="/api/home", tags=["home"])

# What one card draws: a collection filmstrip of up to six tiles, a flow strip of
# up to three outputs, a chat cover of one image and a one-line snippet.
COLLECTION_PREVIEW_ITEMS = 6
FLOW_PREVIEW_MEDIA = 3
CHAT_PREVIEW_MEDIA = 1
CHAT_SNIPPET_CHARS = 240
# Unnamed idle flows are read in batches of this many to find the ones with
# program state; output media are checked for visibility in batches too.
FLOW_BATCH = 100
MEDIA_CHECK_BATCH = 500


class HomeCollectionPreviewItem(BaseModel):
    id: int
    asset_id: int
    revision_id: int
    media_id: int
    file_hash: Optional[str] = None
    file_format: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None


class HomeCollection(BaseModel):
    id: int
    name: str
    project_id: Optional[int] = None
    created_at: str
    updated_at: str
    asset_count: int
    preview_items: list[HomeCollectionPreviewItem]


class HomeMediaRef(BaseModel):
    media_id: int
    file_hash: Optional[str] = None


class HomeFlow(BaseModel):
    id: int
    name: str
    project_id: Optional[int] = None
    execution_state: str
    pending_task_count: int = 0
    root_status_summary: dict[str, int] = {}
    has_load_error: bool = False
    created_at: str
    updated_at: str
    preview_media: list[HomeMediaRef]


class HomeCollectionCard(BaseModel):
    type: Literal["collection"] = "collection"
    collection: HomeCollection


class HomeFlowCard(BaseModel):
    type: Literal["flow"] = "flow"
    flow: HomeFlow


class HomeChatCard(BaseModel):
    type: Literal["chat"] = "chat"
    chat: ChatPreview


class HomeRecentsResponse(BaseModel):
    # Newest first, at most `limit`.
    items: list[Union[HomeCollectionCard, HomeFlowCard, HomeChatCard]]
    # Whether the scope has any collections, flows, or chats at all, including
    # ones too empty to show. Home's first-run welcome needs none.
    has_entities: bool


def _scoped(query, column, project_filter):
    if project_filter is None or project_filter == PROJECT_NONE:
        return query.where(column.is_(None))
    return query.where(column == project_filter)


def _chat_has_messages():
    return exists().where(
        ChatItem.chat_id == Chat.id,
        ChatItem.item_type.in_(["user_message", "assistant_message"]),
        ChatItem.message_text.isnot(None),
        ChatItem.message_text != "",
    )


def _flow_is_empty(flow) -> bool:
    """An unnamed flow with no program state is a stray "New flow" click."""
    if flow.name:
        return False
    if flow.has_load_error or (flow.pending_task_count or 0) > 0:
        return False
    return not flow.root_status_summary


async def _collection_candidates(session, project_filter, limit):
    count = collection_asset_count_column()
    query = (
        collection_summaries_query()
        .having(or_(func.coalesce(Collection.name, "") != "", count > 0))
        .order_by(Collection.updated_at.desc(), Collection.id.desc())
        .limit(limit)
    )
    rows = (await session.execute(_scoped(query, Collection.project_id, project_filter))).all()
    return [(collection.updated_at, "collection", (collection, asset_count)) for collection, asset_count in rows]


async def _chat_candidates(session, project_filter, limit):
    query = (
        select(Chat)
        .where(
            Chat.deleted_at.is_(None),
            Chat.flow_id.is_(None),
            Chat.scope_kind.is_(None), Chat.parent_chat_id.is_(None),
            or_(func.coalesce(Chat.name, "") != "", _chat_has_messages()),
        )
        .order_by(desc(Chat.updated_at), desc(Chat.id))
        .limit(limit)
    )
    chats = (await session.execute(_scoped(query, Chat.project_id, project_filter))).scalars().all()
    return [(chat.updated_at, "chat", chat) for chat in chats]


async def _flow_candidates(session, project_filter, limit):
    """The newest ``limit`` non-empty flows.

    Named flows and flows with pending tasks always qualify, so SQL picks
    those directly. An unnamed idle flow qualifies only if it has program
    state or a load error, which lives outside the database; only unnamed
    flows newer than the last named pick can make the cut, and they are
    checked newest first until enough qualify.
    """
    base = _scoped(select(Flow).where(Flow.deleted_at.is_(None)), Flow.project_id, project_filter)
    order = (desc(Flow.updated_at), desc(Flow.id))
    named = func.coalesce(Flow.name, "") != ""
    pending = func.coalesce(Flow.pending_task_count, 0) > 0
    sure = (await session.execute(base.where(or_(named, pending)).order_by(*order).limit(limit))).scalars().all()
    picked = [(flow.updated_at, flow.id, serialize_flow(flow)) for flow in sure]

    unnamed = base.where(~named, ~pending).order_by(*order)
    if len(sure) >= limit:
        unnamed = unnamed.where(Flow.updated_at >= sure[-1].updated_at)
    found = 0
    offset = 0
    while found < limit:
        batch = (await session.execute(unnamed.offset(offset).limit(FLOW_BATCH))).scalars().all()
        if not batch:
            break
        offset += len(batch)
        for flow in batch:
            serialized = serialize_flow(flow)
            if _flow_is_empty(serialized):
                continue
            picked.append((flow.updated_at, flow.id, serialized))
            found += 1
            if found >= limit:
                break

    picked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [(updated_at, "flow", serialized) for updated_at, _, serialized in picked[:limit]]


async def _scope_has_entities(session, project_filter, include_flows=True) -> bool:
    for model, extra in (
        (Collection, ()),
        (Flow, ()),
        (Chat, (Chat.flow_id.is_(None), Chat.scope_kind.is_(None), Chat.parent_chat_id.is_(None))),
    ):
        if model is Flow and not include_flows:
            continue
        query = _scoped(
            select(model.id).where(model.deleted_at.is_(None), *extra),
            model.project_id,
            project_filter,
        ).limit(1)
        if (await session.execute(query)).first() is not None:
            return True
    return False


def _shown_media_conditions():
    """Media a cover may show: present, not deleted or being deleted, with
    its file available, and not the current payload of a trashed or deleted
    Asset."""
    hidden_by_asset = (
        select(Asset.id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .where(
            AssetRevision.primary_media_id == MediaItem.id,
            or_(Asset.state != "active", Asset.deleted_at.isnot(None)),
        )
        .exists()
    )
    return (
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
        or_(MediaItem.file_unavailable.is_(False), MediaItem.file_unavailable.is_(None)),
        ~hidden_by_asset,
    )


async def _flow_preview_media(session, flow_id: int) -> list[HomeMediaRef]:
    """The first few outputs that can still be shown, in output order."""
    output_ids = flow_output_media_ids(flow_id)
    picked: list[HomeMediaRef] = []
    for start in range(0, len(output_ids), MEDIA_CHECK_BATCH):
        batch = output_ids[start:start + MEDIA_CHECK_BATCH]
        shown = dict(
            (await session.execute(
                select(MediaItem.id, MediaItem.file_hash)
                .where(MediaItem.id.in_(batch), *_shown_media_conditions())
            )).all()
        )
        for mid in batch:
            if mid in shown:
                picked.append(HomeMediaRef(media_id=mid, file_hash=shown[mid]))
                if len(picked) >= FLOW_PREVIEW_MEDIA:
                    return picked
    return picked


@router.get("/recents", response_model=HomeRecentsResponse)
async def get_home_recents(
    project_id: Optional[str] = Query(None),
    limit: int = Query(3, ge=1, le=12),
    include_flows: bool = Query(True),
    session: AsyncSession = Depends(get_db_session),
):
    """The newest collections, flows, and chats worth jumping back into.

    Scoped like the list endpoints: a project's own items, or with no
    ``project_id`` (or ``none``) the items with no project. Empty, unnamed
    entities are skipped, the rest are merged by update time, and only the
    newest ``limit`` are returned, each with just its card artwork.
    """
    project_filter = parse_project_filter(project_id)
    candidates = [
        *await _collection_candidates(session, project_filter, limit),
        *(await _flow_candidates(session, project_filter, limit) if include_flows else []),
        *await _chat_candidates(session, project_filter, limit),
    ]
    candidates.sort(key=lambda c: c[0] or datetime.min, reverse=True)
    selected = candidates[:limit]

    chats = [entity for _, kind, entity in selected if kind == "chat"]
    chat_previews = {
        preview.id: preview
        for preview in await build_chat_previews(
            session, chats,
            media_limit=CHAT_PREVIEW_MEDIA,
            last_message_chars=CHAT_SNIPPET_CHARS,
        )
    }

    items: list[Union[HomeCollectionCard, HomeFlowCard, HomeChatCard]] = []
    for _, kind, entity in selected:
        if kind == "collection":
            collection, asset_count = entity
            items.append(HomeCollectionCard(collection=HomeCollection(
                **collection.to_dict(),
                asset_count=asset_count or 0,
                preview_items=await collection_preview_items(session, collection.id, COLLECTION_PREVIEW_ITEMS),
            )))
        elif kind == "flow":
            flow = entity
            items.append(HomeFlowCard(flow=HomeFlow(
                **flow.model_dump(include=set(HomeFlow.model_fields) - {"preview_media"}),
                preview_media=await _flow_preview_media(session, flow.id),
            )))
        else:
            items.append(HomeChatCard(chat=chat_previews[entity.id]))

    has_entities = bool(items) or await _scope_has_entities(session, project_filter, include_flows)
    return HomeRecentsResponse(items=items, has_entities=has_entities)
