"""
Global search across named entities.

One endpoint powering the omnibox and the full /search page: case-insensitive
name matching over chats, flows, collections, projects, and presets. Tools,
stimpacks, and media are matched elsewhere (tools/stimpacks client-side from
the already-cached catalogs, media via /api/media text search).
"""

import re
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import (
    Asset,
    AssetRevision,
    Collection,
    CollectionAssetItem,
    CollectionSection,
    Chat,
    Flow,
    MediaItem,
    Preset,
    Project,
)
from core.dependencies import get_db_session
from core.logging import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/search", tags=["search"])

# Hard cap on rows fetched per entity type before matching. Entity tables are
# small (user-scale, not library-scale), so a full scan + Python matching is
# fine and lets matching be punctuation-insensitive ("flux2" ~ "Flux.2").
FETCH_CAP = 10000


class MediaRef(BaseModel):
    # Collection previews only: the Asset whose current picture this is.
    asset_id: Optional[int] = None
    media_id: int
    file_hash: Optional[str] = None


class SearchHit(BaseModel):
    id: int
    name: str
    updated_at: Optional[str] = None
    project_id: Optional[int] = None
    # Name of the project the item belongs to (None at the top level).
    project_name: Optional[str] = None
    # Presets only: the tool the preset belongs to.
    tool_id: Optional[str] = None
    # Chats only: most recent generated media, for the row thumbnail.
    thumbnail: Optional[MediaRef] = None
    # Collections only: first items, for the mosaic preview tile.
    preview_items: Optional[List[MediaRef]] = None


class SearchResponse(BaseModel):
    query: str
    chats: List[SearchHit]
    flows: List[SearchHit]
    collections: List[SearchHit]
    projects: List[SearchHit]
    presets: List[SearchHit]


def _normalize(s: str) -> str:
    """Lowercase and strip separators so "flux2" matches "Flux.2"."""
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _tokenize(q: str) -> List[str]:
    return [t for t in (_normalize(part) for part in q.split()) if t]


def _match_and_rank(rows, tokens: List[str], limit: int):
    """Every query token must appear in the normalized name (any order).

    Ranking: normalized-prefix matches first, then contiguous matches, then
    scattered token matches; most recently updated breaks ties.
    """
    joined = "".join(tokens)
    scored = []
    for row in rows:
        name = _normalize(row.name or "")
        if not all(t in name for t in tokens):
            continue
        prefix = 0 if name.startswith(joined) else 1
        contiguous = 0 if joined in name else 1
        updated = row.updated_at
        ts = updated.timestamp() if updated is not None else 0.0
        scored.append(((prefix, contiguous, -ts), row))
    scored.sort(key=lambda item: item[0])
    return [row for _, row in scored[:limit]]


def _hit(row, tool_id: bool = False, project_names: Optional[dict] = None) -> SearchHit:
    project_id = getattr(row, "project_id", None)
    return SearchHit(
        id=row.id,
        name=row.name or "",
        updated_at=row.updated_at.isoformat() if row.updated_at is not None else None,
        project_id=project_id,
        project_name=(project_names or {}).get(project_id) if project_id is not None else None,
        tool_id=row.tool_id if tool_id else None,
    )


async def _chat_thumbnails(session: AsyncSession, chat_ids: List[int]) -> dict:
    """Most recent generated media per chat (matches the sidebar's chat thumbnails)."""
    from routes.chats import collect_chat_media

    media_ids_by_chat, media_info = await collect_chat_media(session, chat_ids)
    thumbnails: dict = {}
    for chat_id, media_ids in media_ids_by_chat.items():
        for media_id in media_ids:
            if media_id in media_info:
                thumbnails[chat_id] = MediaRef(media_id=media_id, file_hash=media_info[media_id])
                break
    return thumbnails


async def _collection_previews(session: AsyncSession, collection_ids: List[int]) -> dict:
    """First items per collection for the 2x2 mosaic (matches sidebar/home collections)."""
    if not collection_ids:
        return {}
    query = (
        select(CollectionSection.collection_id, Asset.id, MediaItem.id, MediaItem.file_hash)
        .join(CollectionAssetItem, CollectionAssetItem.collection_section_id == CollectionSection.id)
        .join(Asset, Asset.id == CollectionAssetItem.asset_id)
        .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
        .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
        .where(
            CollectionSection.collection_id.in_(collection_ids),
            CollectionSection.deleted_at.is_(None),
            CollectionAssetItem.deleted_at.is_(None),
            Asset.state == "active",
            Asset.deleted_at.is_(None),
            AssetRevision.deleted_at.is_(None),
            MediaItem.deleted_at.is_(None),
        )
        .order_by(CollectionSection.collection_id, CollectionAssetItem.display_order)
    )
    previews: dict = {}
    for collection_id, asset_id, media_id, file_hash in (await session.execute(query)).all():
        items = previews.setdefault(collection_id, [])
        if len(items) < 4:
            items.append(MediaRef(asset_id=asset_id, media_id=media_id, file_hash=file_hash))
    return previews


@router.get("", response_model=SearchResponse)
async def global_search(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(8, ge=1, le=50, description="Max results per entity type"),
    project_id: Optional[int] = Query(None, description="Scope chats/flows/collections to a project"),
    session: AsyncSession = Depends(get_db_session),
):
    """Search entity names for the omnibox / search page.

    Without ``project_id`` this covers every project as well as the top level;
    each hit carries ``project_id`` and ``project_name``.
    """
    tokens = _tokenize(q)
    if not tokens:
        return SearchResponse(query=q, chats=[], flows=[], collections=[], projects=[], presets=[])

    async def fetch(model, *extra_filters):
        query = select(model).where(model.deleted_at.is_(None)).limit(FETCH_CAP)
        for f in extra_filters:
            query = query.where(f)
        result = await session.execute(query)
        return result.scalars().all()

    live_projects = await fetch(Project)
    project_names = {p.id: p.name or "" for p in live_projects}

    def scoped(model):
        if project_id is not None:
            return [model.project_id == project_id]
        # Items left behind by a deleted project aren't reachable; skip them.
        return [or_(model.project_id.is_(None), model.project_id.in_(list(project_names) or [0]))]

    # Flow-backed chats surface through their flow, not as standalone chats.
    # Scoped chats (the tool screen's assistant) are never shown as chats.
    chats = await fetch(Chat, Chat.flow_id.is_(None), Chat.scope_kind.is_(None), *scoped(Chat))
    flows = await fetch(Flow, *scoped(Flow))
    collections = await fetch(Collection, *scoped(Collection))
    # Searching projects makes no sense inside a project scope.
    projects = [] if project_id is not None else live_projects
    presets = await fetch(Preset)

    def hits(rows):
        return [_hit(r, project_names=project_names) for r in _match_and_rank(rows, tokens, limit)]

    chat_hits = hits(chats)
    collection_hits = hits(collections)

    # Preview enrichment for the returned hits only (same treatments as the
    # sidebar: chat thumbnail, collection mosaic).
    thumbnails = await _chat_thumbnails(session, [h.id for h in chat_hits])
    previews = await _collection_previews(session, [h.id for h in collection_hits])
    for hit in chat_hits:
        hit.thumbnail = thumbnails.get(hit.id)
    for hit in collection_hits:
        hit.preview_items = previews.get(hit.id)

    return SearchResponse(
        query=q,
        chats=chat_hits,
        flows=hits(flows),
        collections=collection_hits,
        projects=[_hit(r) for r in _match_and_rank(projects, tokens, limit)],
        presets=[_hit(r, tool_id=True) for r in _match_and_rank(presets, tokens, limit)],
    )
