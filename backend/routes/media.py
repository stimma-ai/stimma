"""Core media browsing and search routes."""
import asyncio

from core.logging import get_logger
from typing import Optional, List
from datetime import datetime
from fastapi import APIRouter, Depends, Query, HTTPException, Form, UploadFile, Body
from pydantic import BaseModel, Field
from sqlalchemy import select, or_, and_, func, literal, Integer, update, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import Asset, AssetRevision, Collection, CollectionAssetItem, CollectionSection, Marker, MediaItem, MediaToolLineage, Face, Project, ProjectAsset, ProjectMedia
from asset_association_service import media_compatibility_projections
from core.dependencies import get_db_session
from models.api_models import CollectionSummaryResponse, MediaListResponse, MediaItemResponse, MediaIndexResponse, SimilaritySearchRequest, StructuredContentUpdateRequest
from config import get_settings
from utils.query_builder import (
    build_filtered_query, not_due_for_autodelete, VIDEO_FORMATS, IMAGE_FORMATS, AUDIO_FORMATS,
    TEXT_FORMATS, SET_FORMATS, GRID_FORMATS, LAYOUT_FORMATS, STRUCTURED_FORMATS, RESOLUTION_MAP
)
from utils.similarity import (
    compute_relevance_cutoff,
    score_clip_embeddings,
    filter_items_by_face_similarity,
    parse_similarity_ids,
    sort_similarity_items,
)
from utils.websocket import ws_manager

router = APIRouter(tags=["media"])
log = get_logger(__name__)
SIMILARITY_LOOKUP_CHUNK_SIZE = 500


async def _load_similarity_winners(session: AsyncSession, media_ids, *, payloads: bool = False):
    """Load winner metadata or payloads within SQLite's bind parameter limit."""
    ids = list(media_ids)
    winners = {}
    columns = (MediaItem,) if payloads else (MediaItem.id, MediaItem.created_date, MediaItem.indexed_date)
    for start in range(0, len(ids), SIMILARITY_LOOKUP_CHUNK_SIZE):
        result = await session.execute(select(*columns).where(
            MediaItem.id.in_(ids[start:start + SIMILARITY_LOOKUP_CHUNK_SIZE]),
        ))
        rows = result.scalars().all() if payloads else result.all()
        winners.update((row.id, row) for row in rows)
    return winners


def _scope_media_query_to_project(query, project_id: int, sort_by: str):
    """Apply canonical ProjectAsset membership to a Media-shaped query."""
    if sort_by in ("added_desc", "added_asc"):
        return (
            query.join(
                AssetRevision,
                AssetRevision.primary_media_id == MediaItem.id,
            )
            .join(
                Asset,
                and_(
                    Asset.id == AssetRevision.asset_id,
                    Asset.current_revision_id == AssetRevision.id,
                    Asset.state == "active",
                    Asset.deleted_at.is_(None),
                ),
            )
            .join(
                ProjectAsset,
                and_(
                    ProjectAsset.asset_id == Asset.id,
                    ProjectAsset.project_id == project_id,
                    ProjectAsset.deleted_at.is_(None),
                ),
            )
        )
    project_media_ids = (
        select(AssetRevision.primary_media_id)
        .join(
            Asset,
            and_(
                Asset.id == AssetRevision.asset_id,
                Asset.current_revision_id == AssetRevision.id,
                Asset.state == "active",
                Asset.deleted_at.is_(None),
            ),
        )
        .join(
            ProjectAsset,
            and_(
                ProjectAsset.asset_id == Asset.id,
                ProjectAsset.project_id == project_id,
                ProjectAsset.deleted_at.is_(None),
            ),
        )
        .where(AssetRevision.deleted_at.is_(None))
    )
    return query.where(MediaItem.id.in_(project_media_ids))


def _media_is_current_active_asset_payload(now: Optional[datetime] = None):
    """Ordinary browsers list only the current payload of a live Asset.

    Bare contextual Media (chat/editor/container-retained), historical
    revisions, trashed/deleting Assets, and Assets past their expiration
    deadline never appear in a browser projection — matching the canonical
    /api/assets/browse population.
    """
    now = now or datetime.utcnow()
    return (
        select(1)
        .select_from(AssetRevision)
        .join(Asset, Asset.id == AssetRevision.asset_id)
        .where(
            AssetRevision.primary_media_id == MediaItem.id,
            AssetRevision.deleted_at.is_(None),
            Asset.current_revision_id == AssetRevision.id,
            Asset.state == "active",
            Asset.deleted_at.is_(None),
            or_(Asset.expires_at.is_(None), Asset.expires_at > now),
        )
        .correlate(MediaItem)
        .exists()
    )


def _asset_expires_at_for_media():
    """Correlated Asset.expires_at of the live Asset whose current payload is this Media.

    Lets the legacy /api/media listing apply the Asset-level expiring filters
    (show_expiring/exclude_expiring) that /api/assets applies via a direct join.
    """
    return (
        select(Asset.expires_at)
        .select_from(AssetRevision)
        .join(Asset, Asset.id == AssetRevision.asset_id)
        .where(
            AssetRevision.primary_media_id == MediaItem.id,
            AssetRevision.deleted_at.is_(None),
            Asset.current_revision_id == AssetRevision.id,
            Asset.deleted_at.is_(None),
        )
        .correlate(MediaItem)
        .scalar_subquery()
    )


def similarity_search_population():
    """Media that library-wide similarity searches may return.

    The ordinary browser population: live current-revision Asset payloads
    only. Trashed Assets, historical revisions, bare contextual Media,
    deletion-pending payloads, ephemeral run intermediates, unfinished
    metadata and unavailable files never surface in similarity results.
    Shared by the CLIP similar search route and the agent SDK searches.
    """
    return (
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
        MediaItem.ephemeral_run_id.is_(None),
        MediaItem.metadata_status == 'completed',
        (MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None)),
        _media_is_current_active_asset_payload(),
    )


async def reset_stale_clip_embeddings(session: AsyncSession, item_ids: list[int]) -> None:
    """
    Reset CLIP embeddings for items with stale (wrong dimension) embeddings.
    Sets clip_embedding to NULL and clip_status to 'pending' for re-indexing.
    """
    from sqlalchemy import update
    if not item_ids:
        return

    await session.execute(
        update(MediaItem)
        .where(MediaItem.id.in_(item_ids))
        .values(clip_embedding=None, clip_status='pending')
    )
    await session.commit()
    log.info(f"Reset {len(item_ids)} items with stale CLIP embeddings for re-indexing")


@router.get("/")
async def root():
    """Health check endpoint."""
    return {"status": "ok", "service": "Stimma API"}


@router.get("/api/media", response_model=MediaListResponse)
async def get_media(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    prompt_query: Optional[str] = None,
    text_query: Optional[str] = None,  # Deprecated, kept for backwards compatibility
    media_types: Optional[str] = Query(None, description="Comma-separated media types (images,videos,audio,text,sets,grids,layouts,structured) - OR logic"),
    excluded_media_types: Optional[str] = Query(None, description="Comma-separated media types to exclude (images,videos,audio,text,sets,grids,layouts,structured) - NOT logic"),
    media_type: str = Query("both", pattern="^(images|videos|both)$"),  # Deprecated
    resolutions: Optional[str] = Query(None, description="Comma-separated resolutions (small,medium,large,huge) - OR logic"),
    excluded_resolutions: Optional[str] = Query(None, description="Comma-separated resolutions to exclude (small,medium,large,huge) - NOT logic"),
    exclude_media_type: bool = Query(False, description="Exclude the specified media type instead of including it"),
    exclude_resolution: bool = Query(False, description="Exclude the specified resolution range instead of including it"),
    folders: Optional[str] = Query(None, description="Comma-separated folder paths to filter by (OR logic)"),
    excluded_folders: Optional[str] = Query(None, description="Comma-separated folder paths to exclude"),
    min_mp: Optional[float] = None,
    max_mp: Optional[float] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    similar_to: Optional[str] = Query(None, description="Comma-separated media IDs to find similar items to (supports 1-3 IDs for embedding interpolation)"),
    similar_face_to: Optional[str] = Query(None, description="Comma-separated media IDs to find images with similar faces (supports 1-3 IDs)"),
    similar_to_text: Optional[str] = Query(None, description="Text query to find visually similar images using CLIP text encoding"),
    similarity_threshold: Optional[float] = Query(None, description="Similarity threshold for filtering results (0.0-1.0, default from settings)"),
    similarity_cutoff: Optional[str] = Query(None, pattern="^(auto)$", description="For similar_to_text: 'auto' replaces the flat threshold with a per-query cutoff derived from the score distribution's shape"),
    is_generated: Optional[bool] = Query(None, description="Filter for generated images (true) or non-generated (false)"),
    marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to filter by (OR logic - item must have at least one)"),
    excluded_marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to exclude (NOT logic - item must NOT have any)"),
    tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to filter by (OR logic - item must have at least one)"),
    excluded_tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to exclude (NOT logic - item must NOT have any)"),
    tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to filter by via lineage (OR logic)"),
    excluded_tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to exclude via lineage"),
    tool_id: Optional[str] = Query(None, description="Filter by tool ID that created the media"),
    preset_id: Optional[int] = Query(None, description="Filter by preset ID that was active during generation"),
    show_expiring: Optional[bool] = Query(None, description="Filter for images with auto_delete_at set (expiring generated images)"),
    exclude_expiring: Optional[bool] = Query(None, description="Exclude images with auto_delete_at set (non-expiring images)"),
    project_id: Optional[int] = Query(None, description="Filter to assets attached to a project"),
    project_ids: Optional[str] = Query(None, description="Comma-separated project IDs - item must be in at least one (OR logic)"),
    excluded_project_ids: Optional[str] = Query(None, description="Comma-separated project IDs to exclude - item must not be in any"),
    has_project: Optional[bool] = Query(None, description="True = in any project, False = in no project (library only)"),
    sort_by: str = Query("created_desc", pattern="^(created_desc|created_asc|indexed_desc|indexed_asc|added_desc|added_asc|random|similarity)$"),
    random_seed: Optional[int] = Query(None, description="Seed for stable random ordering"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get paginated list of media items with optional filters.
    """
    # Build query
    query = select(MediaItem)

    # Exclude soft-deleted items by default
    query = query.where(MediaItem.deleted_at.is_(None))
    query = query.where(MediaItem.deletion_pending_at.is_(None))
    query = query.where(_media_is_current_active_asset_payload())

    # Only show items with completed metadata (have file_hash for thumbnails)
    query = query.where(MediaItem.metadata_status == 'completed')

    # Exclude unavailable files (files not found on disk)
    query = query.where(
        (MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None))
    )

    if project_id is not None:
        query = _scope_media_query_to_project(query, project_id, sort_by)

    # Legacy text_query searches recorded prompts.
    if text_query and not prompt_query:
        text_filter = []
        text_filter.append(MediaItem.extracted_prompt.ilike(f"%{text_query}%"))
        if text_filter:
            query = query.where(or_(*text_filter))

    # Backward-compat shim: legacy single-select media_type with optional exclude flag.
    # Only applied when the modern multi-select media_types is not provided.
    if not media_types and media_type != "both":
        if media_type == "videos":
            if exclude_media_type:
                query = query.where(MediaItem.file_format.in_(IMAGE_FORMATS))
            else:
                query = query.where(MediaItem.file_format.in_(VIDEO_FORMATS))
        elif media_type == "images":
            if exclude_media_type:
                query = query.where(MediaItem.file_format.in_(VIDEO_FORMATS))
            else:
                query = query.where(MediaItem.file_format.in_(IMAGE_FORMATS))

    # Backward-compat shim: legacy direct min_mp/max_mp behavior, only when modern resolutions
    # multi-select isn't used. Inverted-range form when exclude_resolution=True.
    legacy_mp = not resolutions and (min_mp is not None or max_mp is not None)
    if legacy_mp:
        if exclude_resolution:
            if min_mp is not None and max_mp is not None:
                query = query.where(or_(
                    MediaItem.megapixels < min_mp,
                    MediaItem.megapixels > max_mp,
                ))
            elif min_mp is not None:
                query = query.where(MediaItem.megapixels < min_mp)
            elif max_mp is not None:
                query = query.where(MediaItem.megapixels > max_mp)
        else:
            if min_mp is not None:
                query = query.where(MediaItem.megapixels >= min_mp)
            if max_mp is not None:
                query = query.where(MediaItem.megapixels <= max_mp)

    # All shared filter semantics live in build_filtered_query so list, find-index, trash,
    # and filter-counts can never disagree.
    query = build_filtered_query(
        query,
        prompt_query=prompt_query,
        media_types=media_types,
        excluded_media_types=excluded_media_types,
        resolutions=resolutions,
        excluded_resolutions=excluded_resolutions,
        folders=folders,
        excluded_folders=excluded_folders,
        is_generated=is_generated,
        marker_ids=marker_ids,
        excluded_marker_ids=excluded_marker_ids,
        tag_ids=tag_ids,
        excluded_tag_ids=excluded_tag_ids,
        project_ids=project_ids,
        excluded_project_ids=excluded_project_ids,
        has_project=has_project,
        tool_ids=tool_ids,
        excluded_tool_ids=excluded_tool_ids,
        tool_id=tool_id,
        preset_id=preset_id,
        created_after=created_after,
        created_before=created_before,
        show_expiring=show_expiring,
        exclude_expiring=exclude_expiring,
        expiration_column=_asset_expires_at_for_media(),
    )

    # Handle similarity search
    similarity_scores = {}
    reference_ids = []

    if similar_to is not None or similar_to_text is not None or similar_face_to is not None:
        from telemetry import get_telemetry_client
        get_telemetry_client().track("similarity_search_used")

    similarity_mode_count = sum(
        value is not None
        for value in (similar_to, similar_to_text, similar_face_to)
    )
    if similarity_mode_count > 1:
        raise HTTPException(
            status_code=400,
            detail="Cannot combine similar_to, similar_to_text, and similar_face_to",
        )

    if similar_to_text is not None:
        # Text-based similarity search using CLIP text encoding
        if not similar_to_text.strip():
            raise HTTPException(status_code=400, detail="similar_to_text cannot be empty")

        # Encode the text using CLIP
        from clip_service import get_clip_service
        clip_service = get_clip_service()
        query_embedding = await asyncio.to_thread(clip_service.encode_text, similar_to_text.strip())

        # Add filter to only include items with embeddings
        query = query.where(MediaItem.clip_embedding.isnot(None))

        result = await session.execute(query.with_only_columns(
            MediaItem.id, MediaItem.clip_embedding, maintain_column_froms=True,
        ))
        all_scores, stale_embedding_ids = await asyncio.to_thread(
            score_clip_embeddings, result.all(), query_embedding,
        )
        threshold = similarity_threshold if similarity_threshold is not None else get_settings().clip_text_similarity_threshold

        # Schedule re-indexing for items with stale embeddings (wrong dimensions)
        if stale_embedding_ids:
            log.warning(f"Found {len(stale_embedding_ids)} items with stale CLIP embeddings (wrong dimensions), scheduling re-index")
            await reset_stale_clip_embeddings(session, stale_embedding_ids)

        # An explicit similarity_threshold always wins. Otherwise 'auto' replaces the flat
        # default with a cutoff derived from this query's own score distribution, so
        # non-visual/absent-concept queries (a flat distribution) return little to nothing
        # while still keeping a homogeneous-but-relevant library (flat-but-high) intact.
        if similarity_cutoff == "auto" and similarity_threshold is None:
            effective_threshold = compute_relevance_cutoff(list(all_scores.values()), absolute_floor=threshold)
        else:
            effective_threshold = threshold

        similarity_scores = {media_id: score for media_id, score in all_scores.items()
                             if score >= effective_threshold}
        # Sort lightweight winner metadata, then load only the requested page.
        winners = await _load_similarity_winners(session, similarity_scores)
        filtered_items = [winners[media_id] for media_id in similarity_scores if media_id in winners]

        # Sort filtered items based on sort_by parameter
        if sort_by == "similarity":
            # Sort by similarity (highest first)
            filtered_items.sort(key=lambda x: similarity_scores[x.id], reverse=True)
        elif sort_by == "created_desc":
            filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=True)
        elif sort_by == "created_asc":
            filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=False)
        elif sort_by == "indexed_desc":
            filtered_items.sort(key=lambda x: x.indexed_date, reverse=True)
        elif sort_by == "indexed_asc":
            filtered_items.sort(key=lambda x: x.indexed_date, reverse=False)
        elif sort_by == "random":
            # For random sort with similarity search, use Python's random with seed
            if random_seed is not None:
                import random as py_random
                temp_items = list(filtered_items)
                py_random.Random(random_seed).shuffle(temp_items)
                filtered_items = temp_items

        # Apply pagination to filtered results
        total = len(filtered_items)
        offset = (page - 1) * page_size
        items = filtered_items[offset:offset + page_size]

        # Reload paginated payloads while preserving similarity ordering.
        if items:
            item_ids = [item.id for item in items]
            items_query = select(MediaItem).where(MediaItem.id.in_(item_ids))
            result = await session.execute(items_query)
            items_with_markers = {item.id: item for item in result.scalars().all()}
            # Preserve ordering from similarity search
            items = [items_with_markers[item_id] for item_id in item_ids if item_id in items_with_markers]
    elif similar_face_to is not None:
        similar_face_to_ids = parse_similarity_ids(similar_face_to, "similar_face_to")
        reference_ids = similar_face_to_ids

        result = await session.execute(query)
        all_items = result.scalars().all()

        filtered_items, similarity_scores = await filter_items_by_face_similarity(
            session,
            all_items,
            similar_face_to_ids,
            similarity_threshold,
        )

        sort_similarity_items(filtered_items, similarity_scores, sort_by, random_seed)

        total = len(filtered_items)
        offset = (page - 1) * page_size
        items = filtered_items[offset:offset + page_size]

        # Reload paginated payloads while preserving similarity ordering.
        if items:
            item_ids = [item.id for item in items]
            items_query = select(MediaItem).where(MediaItem.id.in_(item_ids))
            result = await session.execute(items_query)
            items_with_markers = {item.id: item for item in result.scalars().all()}
            items = [items_with_markers[item_id] for item_id in item_ids if item_id in items_with_markers]
    elif similar_to is not None:
        # Parse comma-separated IDs
        similar_to_ids = parse_similarity_ids(similar_to, "similar_to")

        # Get all reference items
        result = await session.execute(
            select(MediaItem).where(MediaItem.id.in_(similar_to_ids))
        )
        reference_items = result.scalars().all()

        if len(reference_items) != len(similar_to_ids):
            raise HTTPException(status_code=404, detail="One or more reference assets not found")

        # Collect embeddings from all reference items
        from clip_service import CLIP_EMBEDDING_DIM
        reference_embeddings = []
        stale_reference_ids = []
        for item in reference_items:
            if item.clip_embedding is None:
                raise HTTPException(status_code=400, detail=f"Reference asset {item.id} has no CLIP embedding")
            embedding = item.get_embedding()
            # Check embedding dimensions - reject stale embeddings
            if embedding.shape[0] != CLIP_EMBEDDING_DIM:
                stale_reference_ids.append(item.id)
                continue
            reference_embeddings.append(embedding)
            reference_ids.append(item.id)

        # If any reference items have stale embeddings, reset them and return error
        if stale_reference_ids:
            await reset_stale_clip_embeddings(session, stale_reference_ids)
            raise HTTPException(
                status_code=400,
                detail=f"Reference assets {stale_reference_ids} have outdated CLIP embeddings. They have been scheduled for re-indexing. Please try again after CLIP indexing completes."
            )

        if not reference_embeddings:
            raise HTTPException(status_code=400, detail="No valid reference embeddings found")

        # If multiple references, average and normalize the embeddings
        if len(reference_embeddings) == 1:
            query_embedding = reference_embeddings[0]
        else:
            # Average embeddings (interpolation)
            import numpy as np
            avg_embedding = np.mean(reference_embeddings, axis=0)
            # Re-normalize (important for cosine similarity)
            query_embedding = avg_embedding / np.linalg.norm(avg_embedding)

        # Add filter to only include items with embeddings
        query = query.where(MediaItem.clip_embedding.isnot(None))

        result = await session.execute(query.with_only_columns(
            MediaItem.id, MediaItem.clip_embedding, maintain_column_froms=True,
        ))
        all_scores, stale_embedding_ids = await asyncio.to_thread(
            score_clip_embeddings, result.all(), query_embedding,
        )
        threshold = similarity_threshold if similarity_threshold is not None else get_settings().clip_similarity_threshold
        similarity_scores = {media_id: score for media_id, score in all_scores.items()
                             if media_id in reference_ids or score >= threshold}
        winners = await _load_similarity_winners(session, similarity_scores)
        filtered_items = [winners[media_id] for media_id in similarity_scores if media_id in winners]

        # Schedule re-indexing for items with stale embeddings (wrong dimensions)
        if stale_embedding_ids:
            log.warning(f"Found {len(stale_embedding_ids)} items with stale CLIP embeddings (wrong dimensions), scheduling re-index")
            await reset_stale_clip_embeddings(session, stale_embedding_ids)

        # Sort filtered items based on sort_by parameter
        if sort_by == "similarity":
            # Sort by similarity (highest first)
            filtered_items.sort(key=lambda x: similarity_scores[x.id], reverse=True)
        elif sort_by == "created_desc":
            filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=True)
        elif sort_by == "created_asc":
            filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=False)
        elif sort_by == "indexed_desc":
            filtered_items.sort(key=lambda x: x.indexed_date, reverse=True)
        elif sort_by == "indexed_asc":
            filtered_items.sort(key=lambda x: x.indexed_date, reverse=False)
        elif sort_by == "random":
            # For random sort with similarity search, use Python's random with seed
            if random_seed is not None:
                import random as py_random
                temp_items = list(filtered_items)
                py_random.Random(random_seed).shuffle(temp_items)
                filtered_items = temp_items

        # Apply pagination to filtered results
        total = len(filtered_items)
        offset = (page - 1) * page_size
        items = filtered_items[offset:offset + page_size]

        # Reload paginated payloads while preserving similarity ordering.
        if items:
            item_ids = [item.id for item in items]
            items_query = select(MediaItem).where(MediaItem.id.in_(item_ids))
            result = await session.execute(items_query)
            items_with_markers = {item.id: item for item in result.scalars().all()}
            # Preserve ordering from similarity search
            items = [items_with_markers[item_id] for item_id in item_ids if item_id in items_with_markers]
    else:
        # Normal flow without similarity search
        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        result = await session.execute(count_query)
        total = result.scalar()

        # Sorting (similarity sort requires an active similarity search, fall back to created_desc)
        if sort_by == "similarity":
            # Can't sort by similarity without a similarity search active
            # Fall back to created_desc
            sort_by = "created_desc"

        if sort_by == "created_desc":
            query = query.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())
        elif sort_by == "created_asc":
            query = query.order_by(MediaItem.created_date.asc().nulls_last(), MediaItem.id.asc())
        elif sort_by == "indexed_desc":
            query = query.order_by(MediaItem.indexed_date.desc(), MediaItem.id.desc())
        elif sort_by == "indexed_asc":
            query = query.order_by(MediaItem.indexed_date.asc(), MediaItem.id.asc())
        elif sort_by == "added_desc":
            query = query.order_by(ProjectAsset.added_at.desc(), MediaItem.id.desc())
        elif sort_by == "added_asc":
            query = query.order_by(ProjectAsset.added_at.asc(), MediaItem.id.asc())
        elif sort_by == "random":
            # Use stable random value with seed transformation
            # Each item has a fixed random_sort_value (0-1) set on creation
            # The seed transforms this value to produce different orderings
            # Formula: (random_value * seed_multiplier) - FLOOR(random_value * seed_multiplier)
            # This gives serendipity (different seed = different order)
            # with stability (same seed = same order, pagination works)
            seed = random_seed if random_seed is not None else 42
            # Use multiplicative hashing: multiply by seed, take fractional part
            # This creates much better distribution than additive shifting
            # We use a large odd number (seed | 1) to ensure good mixing
            seed_multiplier = literal(seed | 1)  # Ensure odd number for better distribution
            product = MediaItem.random_sort_value * seed_multiplier
            transformed_value = product - func.cast(product, Integer)
            query = query.order_by(
                transformed_value,
                MediaItem.id  # Stable tiebreaker
            )

        # Pagination
        offset = (page - 1) * page_size
        query = query.offset(offset).limit(page_size)

        # Execute query
        result = await session.execute(query)
        items = result.scalars().all()

    # Track search telemetry
    if prompt_query or text_query:
        from telemetry import get_telemetry_client
        query_type = "prompt" if prompt_query else "text"
        get_telemetry_client().track("search_used", {
            "queryType": query_type,
            "hasResults": total > 0,
        })

    # Convert to response model
    media_items = []
    for item_dict in await media_compatibility_projections(session, list(items)):
        # Add similarity score if available
        if item_dict["media_id"] in similarity_scores:
            item_dict['similarity_score'] = similarity_scores[item_dict["media_id"]]
        media_items.append(MediaItemResponse(**item_dict))

    return MediaListResponse(
        items=media_items,
        total=total,
        page=page,
        page_size=page_size,
        reference_ids=reference_ids if reference_ids else None
    )


@router.get("/api/media/ids")
async def get_media_ids(
    prompt_query: Optional[str] = None,
    text_query: Optional[str] = None,
    media_types: Optional[str] = Query(None, description="Comma-separated media types (images,videos,audio,text,sets,grids,layouts,structured) - OR logic"),
    excluded_media_types: Optional[str] = Query(None, description="Comma-separated media types to exclude (images,videos,audio,text,sets,grids,layouts,structured) - NOT logic"),
    media_type: str = Query("both", pattern="^(images|videos|both)$"),
    resolutions: Optional[str] = Query(None, description="Comma-separated resolutions (small,medium,large,huge) - OR logic"),
    excluded_resolutions: Optional[str] = Query(None, description="Comma-separated resolutions to exclude (small,medium,large,huge) - NOT logic"),
    exclude_media_type: bool = Query(False, description="Exclude the specified media type instead of including it"),
    exclude_resolution: bool = Query(False, description="Exclude the specified resolution range instead of including it"),
    folders: Optional[str] = Query(None, description="Comma-separated folder paths to filter by (OR logic)"),
    excluded_folders: Optional[str] = Query(None, description="Comma-separated folder paths to exclude"),
    min_mp: Optional[float] = None,
    max_mp: Optional[float] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    similar_to: Optional[str] = Query(None, description="Comma-separated media IDs to find similar items to (supports 1-3 IDs for embedding interpolation)"),
    similar_face_to: Optional[str] = Query(None, description="Comma-separated media IDs to find images with similar faces (supports 1-3 IDs)"),
    similarity_threshold: Optional[float] = Query(None, description="Similarity threshold for filtering results (0.0-1.0, default from settings)"),
    marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to filter by (OR logic - item must have at least one)"),
    excluded_marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to exclude (NOT logic - item must NOT have any)"),
    tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to filter by (OR logic - item must have at least one)"),
    excluded_tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to exclude (NOT logic - item must NOT have any)"),
    tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to filter by via lineage (OR logic)"),
    excluded_tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to exclude via lineage"),
    show_expiring: Optional[bool] = Query(None, description="Filter for images with auto_delete_at set (expiring generated images)"),
    exclude_expiring: Optional[bool] = Query(None, description="Exclude images with auto_delete_at set (non-expiring images)"),
    project_id: Optional[int] = Query(None, description="Filter to assets attached to a project"),
    project_ids: Optional[str] = Query(None, description="Comma-separated project IDs - item must be in at least one (OR logic)"),
    excluded_project_ids: Optional[str] = Query(None, description="Comma-separated project IDs to exclude - item must not be in any"),
    has_project: Optional[bool] = Query(None, description="True = in any project, False = in no project (library only)"),
    sort_by: str = Query("created_desc", pattern="^(created_desc|created_asc|indexed_desc|indexed_asc|added_desc|added_asc|random|similarity)$"),
    random_seed: Optional[int] = Query(None, description="Seed for stable random ordering"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get list of all media item IDs matching the current filters (no pagination).
    Returns IDs in the order specified by sort_by.
    """
    # This endpoint reuses the same filter logic as /api/media but returns only IDs
    # We'll build the same query and return just the IDs

    query = select(MediaItem.id)

    # Exclude soft-deleted items by default
    query = query.where(MediaItem.deleted_at.is_(None))
    query = query.where(MediaItem.deletion_pending_at.is_(None))
    query = query.where(_media_is_current_active_asset_payload())
    # Never surface ephemeral one-shot-run intermediates
    query = query.where(MediaItem.ephemeral_run_id.is_(None))

    # Only show items with completed metadata (have file_hash for thumbnails)
    query = query.where(MediaItem.metadata_status == 'completed')

    # Exclude unavailable files (files not found on disk)
    query = query.where(
        (MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None))
    )

    if project_id is not None:
        query = _scope_media_query_to_project(query, project_id, sort_by)

    # text_query backwards compat (deprecated)
    if text_query and not prompt_query:
        text_filter = []
        text_filter.append(MediaItem.extracted_prompt.ilike(f"%{text_query}%"))
        if text_filter:
            query = query.where(or_(*text_filter))

    # Legacy single-select media_type backwards compat (only when modern multi-select isn't used)
    if not media_types and media_type != "both":
        if media_type == "videos":
            if exclude_media_type:
                query = query.where(MediaItem.file_format.in_(IMAGE_FORMATS))
            else:
                query = query.where(MediaItem.file_format.in_(VIDEO_FORMATS))
        elif media_type == "images":
            if exclude_media_type:
                query = query.where(MediaItem.file_format.in_(VIDEO_FORMATS))
            else:
                query = query.where(MediaItem.file_format.in_(IMAGE_FORMATS))

    # Legacy direct min_mp/max_mp behavior, only when modern resolutions multi-select isn't used
    if not resolutions and (min_mp is not None or max_mp is not None):
        if exclude_resolution:
            if min_mp is not None and max_mp is not None:
                query = query.where(or_(MediaItem.megapixels < min_mp, MediaItem.megapixels > max_mp))
            elif min_mp is not None:
                query = query.where(MediaItem.megapixels < min_mp)
            elif max_mp is not None:
                query = query.where(MediaItem.megapixels > max_mp)
        else:
            if min_mp is not None:
                query = query.where(MediaItem.megapixels >= min_mp)
            if max_mp is not None:
                query = query.where(MediaItem.megapixels <= max_mp)

    # All shared filter semantics come from the helper.
    query = build_filtered_query(
        query,
        prompt_query=prompt_query,
        media_types=media_types,
        excluded_media_types=excluded_media_types,
        resolutions=resolutions,
        excluded_resolutions=excluded_resolutions,
        folders=folders,
        excluded_folders=excluded_folders,
        marker_ids=marker_ids,
        excluded_marker_ids=excluded_marker_ids,
        tag_ids=tag_ids,
        excluded_tag_ids=excluded_tag_ids,
        project_ids=project_ids,
        excluded_project_ids=excluded_project_ids,
        has_project=has_project,
        tool_ids=tool_ids,
        excluded_tool_ids=excluded_tool_ids,
        show_expiring=show_expiring,
        exclude_expiring=exclude_expiring,
        expiration_column=_asset_expires_at_for_media(),
    )

    if similar_to is not None and similar_face_to is not None:
        raise HTTPException(status_code=400, detail="Cannot combine similar_to and similar_face_to")

    # For similarity search, we need to handle it differently
    if similar_face_to is not None:
        similar_face_to_ids = parse_similarity_ids(similar_face_to, "similar_face_to")

        result = await session.execute(query)
        all_ids = [row[0] for row in result.all()]

        items_result = await session.execute(
            select(MediaItem).where(MediaItem.id.in_(all_ids))
        )
        all_items = items_result.scalars().all()

        filtered_items, similarity_scores = await filter_items_by_face_similarity(
            session,
            all_items,
            similar_face_to_ids,
            similarity_threshold,
        )

        sort_similarity_items(filtered_items, similarity_scores, sort_by, random_seed)

        return {"ids": [item.id for item in filtered_items]}

    if similar_to is not None:
        # Parse comma-separated IDs
        similar_to_ids = parse_similarity_ids(similar_to, "similar_to")

        if similar_to_ids:
            # Get reference items and compute similarities
            result = await session.execute(
                select(MediaItem).where(MediaItem.id.in_(similar_to_ids))
            )
            reference_items = result.scalars().all()

            if len(reference_items) != len(similar_to_ids):
                raise HTTPException(status_code=404, detail="One or more reference assets not found")

            # Collect embeddings
            from clip_service import CLIP_EMBEDDING_DIM
            reference_embeddings = []
            stale_reference_ids = []
            for item in reference_items:
                if item.clip_embedding is None:
                    raise HTTPException(status_code=400, detail=f"Reference asset {item.id} has no CLIP embedding")
                embedding = item.get_embedding()
                if embedding.shape[0] != CLIP_EMBEDDING_DIM:
                    stale_reference_ids.append(item.id)
                    continue
                reference_embeddings.append(embedding)

            if stale_reference_ids:
                await reset_stale_clip_embeddings(session, stale_reference_ids)
                raise HTTPException(
                    status_code=400,
                    detail=f"Reference assets {stale_reference_ids} have outdated CLIP embeddings. They have been scheduled for re-indexing. Please try again after CLIP indexing completes."
                )

            if not reference_embeddings:
                raise HTTPException(status_code=400, detail="No valid reference embeddings found")

            # Average and normalize if multiple references
            if len(reference_embeddings) == 1:
                query_embedding = reference_embeddings[0]
            else:
                import numpy as np
                avg_embedding = np.mean(reference_embeddings, axis=0)
                query_embedding = avg_embedding / np.linalg.norm(avg_embedding)

            # Get all items with embeddings
            query = query.where(MediaItem.clip_embedding.isnot(None))
            # The previous full-row ID lookup established ID order for ties.
            result = await session.execute(query.with_only_columns(
                MediaItem.id, MediaItem.clip_embedding, maintain_column_froms=True,
            ).order_by(MediaItem.id))
            all_scores, stale_embedding_ids = await asyncio.to_thread(
                score_clip_embeddings, result.all(), query_embedding,
            )
            threshold = similarity_threshold if similarity_threshold is not None else get_settings().clip_similarity_threshold
            similarity_scores = {media_id: score for media_id, score in all_scores.items()
                                 if media_id in similar_to_ids or score >= threshold}
            winners = await _load_similarity_winners(session, similarity_scores)
            filtered_items = [winners[media_id] for media_id in similarity_scores if media_id in winners]

            # Schedule re-indexing for items with stale embeddings
            if stale_embedding_ids:
                log.warning(f"Found {len(stale_embedding_ids)} items with stale CLIP embeddings, scheduling re-index")
                await reset_stale_clip_embeddings(session, stale_embedding_ids)

            # Sort by similarity or other criteria
            if sort_by == "similarity":
                filtered_items.sort(key=lambda x: similarity_scores[x.id], reverse=True)
            elif sort_by == "created_desc":
                filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=True)
            elif sort_by == "created_asc":
                filtered_items.sort(key=lambda x: x.created_date if x.created_date else datetime.min, reverse=False)
            elif sort_by == "indexed_desc":
                filtered_items.sort(key=lambda x: x.indexed_date, reverse=True)
            elif sort_by == "indexed_asc":
                filtered_items.sort(key=lambda x: x.indexed_date, reverse=False)
            elif sort_by == "random":
                if random_seed is not None:
                    import random as py_random
                    temp_items = list(filtered_items)
                    py_random.Random(random_seed).shuffle(temp_items)
                    filtered_items = temp_items

            return {"ids": [item.id for item in filtered_items]}

    # Normal sorting (non-similarity) - use ID as tiebreaker for stable ordering
    if sort_by == "created_desc":
        query = query.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())
    elif sort_by == "created_asc":
        query = query.order_by(MediaItem.created_date.asc().nulls_last(), MediaItem.id.asc())
    elif sort_by == "indexed_desc":
        query = query.order_by(MediaItem.indexed_date.desc(), MediaItem.id.desc())
    elif sort_by == "indexed_asc":
        query = query.order_by(MediaItem.indexed_date.asc(), MediaItem.id.asc())
    elif sort_by == "added_desc":
        query = query.order_by(ProjectAsset.added_at.desc(), MediaItem.id.desc())
    elif sort_by == "added_asc":
        query = query.order_by(ProjectAsset.added_at.asc(), MediaItem.id.asc())
    elif sort_by == "random":
        if random_seed is not None:
            query = query.order_by(func.random())  # Note: This won't use seed properly, would need DB-specific handling

    # Execute query
    result = await session.execute(query)
    ids = [row[0] for row in result.all()]

    return {"ids": ids}


@router.post("/api/media/check-existence")
async def check_media_existence(
    media_ids: List[int],
    session: AsyncSession = Depends(get_db_session)
):
    """
    Check which media IDs still exist (not permanently deleted).
    Returns the subset of IDs that exist in the database.
    Useful for validating cached references (e.g., chat attachments).
    """
    if not media_ids:
        return {"existing_ids": [], "missing_ids": []}

    # Query for existing IDs (including trashed - they still exist, just in trash)
    from utils.sql_chunks import sql_in_chunks

    existing_set: set[int] = set()
    for chunk in sql_in_chunks(dict.fromkeys(media_ids)):
        existing_set.update(
            await session.scalars(select(MediaItem.id).where(MediaItem.id.in_(chunk)))
        )

    existing_ids = [mid for mid in media_ids if mid in existing_set]
    missing_ids = [mid for mid in media_ids if mid not in existing_set]

    return {"existing_ids": existing_ids, "missing_ids": missing_ids}


class BatchGetMediaRequest(BaseModel):
    media_ids: List[int] = Field(default_factory=list)
    include_trashed: bool = False


@router.post("/api/media/batch-get")
async def batch_get_media_items(
    request: BatchGetMediaRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Fetch multiple media items in one query, mirroring GET /api/media/{media_id}."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in request.media_ids if mid is not None))
    if not unique_ids:
        return {"items": {}}

    from utils.sql_chunks import sql_in_chunks

    fetched: list[MediaItem] = []
    for chunk in sql_in_chunks(unique_ids):
        query = select(MediaItem).where(
            MediaItem.id.in_(chunk),
            MediaItem.ephemeral_run_id.is_(None),
            MediaItem.deletion_pending_at.is_(None),
        )
        if not request.include_trashed:
            query = query.where(
                MediaItem.deleted_at.is_(None),
                not_due_for_autodelete(),
            )
        result = await session.execute(query)
        fetched.extend(result.scalars().all())

    if not fetched:
        return {"items": {}}

    projections = await media_compatibility_projections(session, fetched)
    visible: list[dict] = []
    for item_dict in projections:
        if (
            item_dict.get("asset_state") is not None
            and item_dict["asset_state"] != "active"
            and not request.include_trashed
        ):
            continue
        visible.append(item_dict)

    if not visible:
        return {"items": {}}

    from media_sidecars import companions_for_media_batch
    from core.profile_context import get_current_profile

    visible_ids = [item_dict["id"] for item_dict in visible]
    sidecars_by_media = await companions_for_media_batch(
        session, visible_ids, get_current_profile(), include_paths=False
    )
    items_by_id = {}
    for item_dict in visible:
        item_dict["sidecars"] = sidecars_by_media.get(item_dict["id"], [])
        items_by_id[str(item_dict["id"])] = MediaItemResponse(**item_dict)

    return {"items": items_by_id}


@router.get("/api/media/{media_id}", response_model=MediaItemResponse)
async def get_media_item(
    media_id: int,
    include_trashed: bool = Query(False, description="Include trashed items"),
    session: AsyncSession = Depends(get_db_session)
):
    """Get a single media item by ID."""
    query = select(MediaItem).where(MediaItem.id == media_id)

    if not include_trashed:
        query = query.where(MediaItem.deleted_at.is_(None))
        # Media availability is owner-driven; historical payload deadlines are inert.
        query = query.where(not_due_for_autodelete())
    # Ephemeral one-shot-run intermediates never resolve, even with include_trashed.
    query = query.where(MediaItem.ephemeral_run_id.is_(None))
    # The privacy-deletion barrier is absolute: once a payload is queued for
    # secure deletion it must not resolve, trashed views included.
    query = query.where(MediaItem.deletion_pending_at.is_(None))

    result = await session.execute(query)
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    item_dict = (await media_compatibility_projections(session, [item]))[0]
    if (
        item_dict.get("asset_state") is not None
        and item_dict["asset_state"] != "active"
        and not include_trashed
    ):
        raise HTTPException(status_code=404, detail="Asset not found")
    from media_sidecars import companions_for_media
    from core.profile_context import get_current_profile
    item_dict["sidecars"] = await companions_for_media(session, media_id, get_current_profile(), include_paths=False)
    return MediaItemResponse(**item_dict)


@router.get("/api/media/{media_id}/content")
async def get_media_content(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get parsed content for structured media types (text, sets, grids).

    For sets and grids, file references are resolved to their MediaItem records.
    Returns 404 for non-structured media types (images, videos, audio).

    Response format varies by type:
    - .md: {format: 'markdown', frontmatter, content, images: [{alt, path, resolved: {...}}, ...]}
    - .stimmaset.json: {version, title?, items: [{path, resolved: {media_id, file_hash, ...}}, ...]}
    - .stimmagrid.json: {version, rows, cols, row_headers?, col_headers?, cells: [{row, col, path, resolved: {...}}, ...]}
    - .stimmasprite.json: the sprite document with a `resolved` block on every media reference
    """
    from structured_media import get_structured_content, parse_structured_content

    # Fetch the media item
    result = await session.execute(
        select(MediaItem).where(
            MediaItem.id == media_id,
            MediaItem.deleted_at.is_(None),
            MediaItem.deletion_pending_at.is_(None),
            MediaItem.ephemeral_run_id.is_(None),
            not_due_for_autodelete(),
        )
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Check if this is a structured type
    structured_formats = {'md', 'stimmaset.json', 'stimmagrid.json', 'stimmasprite.json', 'stimmapackage', 'stimmasheet.html', 'stimmaelement'}
    if item.file_format.lower() not in structured_formats:
        raise HTTPException(
            status_code=404,
            detail=f"Content endpoint not available for media type: {item.file_format}"
        )

    # Normalized containers resolve linked Assets through their current heads;
    # legacy manifests remain the compatibility fallback during migration.
    content = None
    if item.file_format.lower() in {"stimmaset.json", "stimmagrid.json", "stimmasprite.json", "stimmapackage", "stimmasheet.html", "stimmaelement"}:
        from container_service import get_normalized_container_content
        content = await get_normalized_container_content(
            session, container_media=item
        )
    if content is None:
        content = await get_structured_content(session, item)

    if content is None:
        log.error(f"Failed to get structured content for media {media_id} (format={item.file_format}, raw_metadata_len={len(item.raw_metadata) if item.raw_metadata else 0})")
        raise HTTPException(
            status_code=500,
            detail="Failed to parse structured content"
        )

    return content


@router.patch("/api/media/{media_id}/content")
async def update_media_content(
    media_id: int,
    update_data: StructuredContentUpdateRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """Update stable container metadata without mutating Revision payloads."""

    # Fetch the media item
    result = await session.execute(
        select(MediaItem).where(
            MediaItem.id == media_id,
            MediaItem.deleted_at.is_(None),
            MediaItem.ephemeral_run_id.is_(None),
        )
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Check if this is a structured type that supports titles
    supported_formats = {'stimmaset.json', 'stimmagrid.json'}
    if item.file_format.lower() not in supported_formats:
        raise HTTPException(
            status_code=400,
            detail=f"Content update not supported for media type: {item.file_format}"
        )

    from database import AssetRevision

    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if revision is None:
        raise HTTPException(
            status_code=409,
            detail="Container Media has not been materialized as an Asset",
        )
    asset = await session.get(Asset, revision.asset_id)
    if asset is None or asset.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Container Asset not found")
    if update_data.title is not None:
        asset.title = update_data.title or None
        asset.updated_at = datetime.utcnow()

    await session.commit()

    # Broadcast update with the shared compatibility projection so this event's
    # `media` payload carries the same shape (media_id, asset_state, markers,
    # tags, revision_id, …) as every other media_updated broadcast.
    projection = (await media_compatibility_projections(session, [item]))[0]
    await ws_manager.broadcast('media_updated', {
        'media_id': media_id,
        'asset_id': asset.id,
        'fields': ['title'],
        'media': projection,
    })

    return {"status": "success", "asset_id": asset.id, "title": asset.title}


@router.delete("/api/media/{media_id}/auto-delete")
async def remove_auto_delete(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """Compatibility endpoint that retains the Asset owning this Media."""
    # Find the media item
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    media_item = result.scalar_one_or_none()

    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    from utils.background_tasks import clear_auto_delete_for_media

    await clear_auto_delete_for_media(session, [media_id], ws_manager)

    return {"status": "success", "message": "Auto-delete removed"}


@router.get("/api/media/{media_id}/collections", response_model=List[CollectionSummaryResponse])
async def get_media_collections(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Get all collections that contain this media item."""
    # First verify the media item exists (ephemeral one-shot intermediates read as gone)
    media_result = await session.execute(
        select(MediaItem).where(
            MediaItem.id == media_id,
            MediaItem.ephemeral_run_id.is_(None),
        )
    )
    media_item = media_result.scalar_one_or_none()

    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if revision is None:
        return []

    # Organization belongs to the Asset, even through this Media-shaped route.
    result = await session.execute(
        select(Collection)
        .join(CollectionSection, and_(CollectionSection.collection_id == Collection.id, CollectionSection.deleted_at.is_(None)))
        .join(CollectionAssetItem, CollectionAssetItem.collection_section_id == CollectionSection.id)
        .where(
            CollectionAssetItem.asset_id == revision.asset_id,
            CollectionAssetItem.deleted_at.is_(None),
        )
        .where(Collection.deleted_at.is_(None))
        .order_by(Collection.name)
    )
    collections = result.scalars().all()

    return [CollectionSummaryResponse(**collection.to_dict()) for collection in collections]


@router.get("/api/media/{media_id}/projects")
async def get_media_projects(
    media_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """Get all projects that contain this media item."""
    media_result = await session.execute(
        select(MediaItem).where(
            MediaItem.id == media_id,
            MediaItem.ephemeral_run_id.is_(None),
        )
    )
    media_item = media_result.scalar_one_or_none()

    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if revision is None:
        return []

    result = await session.execute(
        select(Project)
        .join(ProjectAsset, ProjectAsset.project_id == Project.id)
        .where(
            ProjectAsset.asset_id == revision.asset_id,
            ProjectAsset.deleted_at.is_(None),
            Project.deleted_at.is_(None),
        )
        .order_by(Project.name.asc())
    )
    projects = result.scalars().all()
    return [{"id": p.id, "name": p.name} for p in projects]


@router.get("/api/media/{media_id}/faces")
async def get_media_faces(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Get all detected faces for a media item."""
    # Verify media item exists
    media_result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    media_item = media_result.scalar_one_or_none()

    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Get faces for this media item
    from database import Face
    result = await session.execute(
        select(Face)
        .where(Face.media_id == media_id)
        .order_by(Face.confidence.desc())
    )
    faces = result.scalars().all()

    return {"faces": [face.to_dict() for face in faces]}


@router.get("/api/media/{media_id}/speech")
async def get_media_speech(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """What is said in an audio or video item, with a time for each word.

    ``state``: "words", "none" (nobody speaks), "unclear" (a voice, but not in a language that can be
    made out), "pending" (not listened to yet), "failed", or "skipped" (it can't hold speech). Each word is
    ``[text, start, end, sure, time_sure]``: seconds of the file, how sure the word is from 0 to 1,
    and whether its time is sure enough to cut on.
    """
    from speech.store import as_answer, stored_speech

    status = await session.scalar(select(MediaItem.speech_status).where(MediaItem.id == media_id))
    if status is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return as_answer(status, await stored_speech(session, media_id))


@router.get("/api/media/{media_id}/find-index", response_model=MediaIndexResponse)
async def find_media_index(
    media_id: int,
    prompt_query: Optional[str] = None,
    media_types: Optional[str] = Query(None, description="Comma-separated media types (images,videos,audio,text,sets,grids,layouts,structured) - OR logic"),
    excluded_media_types: Optional[str] = Query(None, description="Comma-separated media types to exclude - NOT logic"),
    resolutions: Optional[str] = Query(None, description="Comma-separated resolutions (small,medium,large,huge)"),
    excluded_resolutions: Optional[str] = Query(None, description="Comma-separated resolutions to exclude (small,medium,large,huge)"),
    folders: Optional[str] = Query(None, description="Comma-separated folder paths"),
    excluded_folders: Optional[str] = Query(None, description="Comma-separated folder paths to exclude"),
    min_mp: Optional[float] = None,
    max_mp: Optional[float] = None,
    similar_to: Optional[str] = Query(None, description="Comma-separated media IDs for similarity search (rejected — see below)"),
    similar_face_to: Optional[str] = Query(None, description="Comma-separated media IDs for face similarity search (rejected — see below)"),
    similar_to_text: Optional[str] = Query(None, description="Text query for CLIP-based similarity (rejected — see below)"),
    similarity_threshold: Optional[float] = Query(None, description="Similarity threshold (0.0-1.0)"),
    is_generated: Optional[bool] = Query(None, description="Filter for generated images (true) or non-generated (false)"),
    marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to filter by (OR logic)"),
    excluded_marker_ids: Optional[str] = Query(None, description="Comma-separated marker IDs to exclude (NOT logic)"),
    tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to filter by (OR logic)"),
    excluded_tag_ids: Optional[str] = Query(None, description="Comma-separated tag IDs to exclude (NOT logic)"),
    tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to filter by via lineage (OR logic)"),
    excluded_tool_ids: Optional[str] = Query(None, description="Comma-separated full_tool_ids to exclude via lineage"),
    tool_id: Optional[str] = Query(None, description="Filter by tool ID that created the media"),
    preset_id: Optional[int] = Query(None, description="Filter by preset ID that was active during generation"),
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    show_expiring: Optional[bool] = Query(None, description="Filter for images with auto_delete_at set"),
    exclude_expiring: Optional[bool] = Query(None, description="Exclude images with auto_delete_at set"),
    project_id: Optional[int] = Query(None, description="Filter to assets attached to a project"),
    project_ids: Optional[str] = Query(None, description="Comma-separated project IDs - item must be in at least one (OR logic)"),
    excluded_project_ids: Optional[str] = Query(None, description="Comma-separated project IDs to exclude - item must not be in any"),
    has_project: Optional[bool] = Query(None, description="True = in any project, False = in no project (library only)"),
    scope: Optional[str] = Query(None, description="'unfiled' = only assets in no project (top-level browser default), 'all' = no constraint"),
    sort_by: str = Query("created_desc", pattern="^(created_desc|created_asc|indexed_desc|indexed_asc|added_desc|added_asc|random|similarity)$"),
    random_seed: Optional[int] = Query(None, description="Seed for stable random ordering"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Find the index position of a media item within the current filtered/sorted result set.
    Used by the grid → slideshow handoff so the slideshow opens at the right item even
    after background DB changes.

    Similarity search (similar_to, similar_to_text, similar_face_to) is rejected with HTTP 400: indices are
    unstable in similarity mode, and the slideshow handoff for similarity uses the shared
    in-memory mediaList cache instead.
    """
    # Reject similarity modes — caller must use cache-based lookup instead.
    if similar_to is not None or similar_to_text is not None or similar_face_to is not None:
        raise HTTPException(
            status_code=400,
            detail="find-index does not support similarity search (indices are unstable in similarity mode)"
        )

    # First verify the item exists
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    target_item = result.scalar_one_or_none()
    if not target_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Build the same query as get_media (without pagination), routed through the shared
    # filter helper so semantics can never drift between list and find-index.
    query = select(MediaItem.id)

    # Endpoint-specific pre-filters (mirror get_media)
    query = query.where(MediaItem.deleted_at.is_(None))
    query = query.where(MediaItem.deletion_pending_at.is_(None))
    query = query.where(_media_is_current_active_asset_payload())
    query = query.where(MediaItem.ephemeral_run_id.is_(None))
    query = query.where(MediaItem.metadata_status == 'completed')
    query = query.where(
        (MediaItem.file_unavailable == False) | (MediaItem.file_unavailable.is_(None))
    )

    if scope not in (None, "all", "unfiled"):
        raise HTTPException(status_code=422, detail="scope must be 'all' or 'unfiled'")
    # Mirror the asset browser: scope=unfiled at the top level means "in no project".
    if scope == "unfiled" and project_id is None and has_project is None:
        has_project = False

    # Project membership: when sorting by added_at we need a join so the sort column is available
    if project_id is not None:
        query = _scope_media_query_to_project(query, project_id, sort_by)

    # All shared filters
    query = build_filtered_query(
        query,
        prompt_query=prompt_query,
        media_types=media_types,
        excluded_media_types=excluded_media_types,
        resolutions=resolutions,
        excluded_resolutions=excluded_resolutions,
        folders=folders,
        excluded_folders=excluded_folders,
        is_generated=is_generated,
        marker_ids=marker_ids,
        excluded_marker_ids=excluded_marker_ids,
        tag_ids=tag_ids,
        excluded_tag_ids=excluded_tag_ids,
        project_ids=project_ids,
        excluded_project_ids=excluded_project_ids,
        has_project=has_project,
        tool_ids=tool_ids,
        excluded_tool_ids=excluded_tool_ids,
        tool_id=tool_id,
        preset_id=preset_id,
        created_after=created_after,
        created_before=created_before,
        show_expiring=show_expiring,
        exclude_expiring=exclude_expiring,
        expiration_column=_asset_expires_at_for_media(),
        min_mp=min_mp,
        max_mp=max_mp,
    )

    # similarity sort can't be ordered by SQL — caller already rejected via similar_to/similar_to_text.
    # Treat sort_by="similarity" as created_desc for safety.
    if sort_by == "similarity":
        sort_by = "created_desc"

    # Apply sorting — must match get_media so the index is meaningful.
    if sort_by == "created_desc":
        query = query.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())
    elif sort_by == "created_asc":
        query = query.order_by(MediaItem.created_date.asc().nulls_last(), MediaItem.id.asc())
    elif sort_by == "indexed_desc":
        query = query.order_by(MediaItem.indexed_date.desc(), MediaItem.id.desc())
    elif sort_by == "indexed_asc":
        query = query.order_by(MediaItem.indexed_date.asc(), MediaItem.id.asc())
    elif sort_by == "added_desc":
        if project_id is not None:
            query = query.order_by(ProjectAsset.added_at.desc(), MediaItem.id.desc())
        else:
            query = query.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())
    elif sort_by == "added_asc":
        if project_id is not None:
            query = query.order_by(ProjectAsset.added_at.asc(), MediaItem.id.asc())
        else:
            query = query.order_by(MediaItem.created_date.asc().nulls_last(), MediaItem.id.asc())
    elif sort_by == "random":
        # Mirror get_media: stable seeded ordering using each item's random_sort_value.
        # MUST match get_media exactly or the index will be wrong.
        seed = random_seed if random_seed is not None else 42
        seed_multiplier = literal(seed | 1)
        product = MediaItem.random_sort_value * seed_multiplier
        transformed_value = product - func.cast(product, Integer)
        query = query.order_by(transformed_value, MediaItem.id)

    result = await session.execute(query)
    all_ids = [row[0] for row in result.fetchall()]

    try:
        index = all_ids.index(media_id)
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="Item not found in current filtered result set"
        )

    return MediaIndexResponse(
        media_id=media_id,
        index=index,
        total=len(all_ids)
    )


@router.post("/api/search/similar", response_model=MediaListResponse)
async def search_similar(
    request: SimilaritySearchRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Find similar images using CLIP embeddings.
    """
    # Get the query item
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == request.media_id)
    )
    query_item = result.scalar_one_or_none()

    if not query_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    if query_item.clip_embedding is None:
        raise HTTPException(status_code=400, detail="Asset has no CLIP embedding")

    from clip_service import CLIP_EMBEDDING_DIM
    query_embedding = query_item.get_embedding()

    # Check if query item has stale embedding
    if query_embedding.shape[0] != CLIP_EMBEDDING_DIM:
        await reset_stale_clip_embeddings(session, [request.media_id])
        raise HTTPException(
            status_code=400,
            detail="Reference asset has outdated CLIP embedding. It has been scheduled for re-indexing. Please try again after CLIP indexing completes."
        )

    result = await session.execute(
        select(MediaItem.id, MediaItem.clip_embedding).where(
            MediaItem.clip_embedding.isnot(None),
            MediaItem.id != request.media_id,
            *similarity_search_population(),
        )
    )
    all_scores, stale_embedding_ids = await asyncio.to_thread(
        score_clip_embeddings, result.all(), query_embedding,
    )

    # Schedule re-indexing for items with stale embeddings
    if stale_embedding_ids:
        log.warning(f"Found {len(stale_embedding_ids)} items with stale CLIP embeddings, scheduling re-index")
        await reset_stale_clip_embeddings(session, stale_embedding_ids)

    threshold = get_settings().clip_similarity_threshold
    scores_by_id = {media_id: score for media_id, score in all_scores.items() if score >= threshold}
    # Preserve the existing sort-before-filter behavior, including NaN scores.
    ordered_ids = [media_id for media_id in sorted(all_scores, key=all_scores.get, reverse=True)
                   if media_id in scores_by_id]
    winners = await _load_similarity_winners(session, ordered_ids, payloads=True)
    filtered_items = [winners[media_id] for media_id in ordered_ids if media_id in winners]

    media_items = []
    for item_dict in await media_compatibility_projections(
        session, filtered_items
    ):
        item_dict['similarity_score'] = scores_by_id[item_dict["media_id"]]
        media_items.append(MediaItemResponse(**item_dict))

    return MediaListResponse(
        items=media_items,
        total=len(media_items),
        page=1,
        page_size=len(media_items)
    )


# ============================================================================
# STRUCTURED MEDIA CREATION ENDPOINTS
# ============================================================================

class CreateSetRequest(BaseModel):
    """Request body for creating a set from media items."""
    media_ids: List[int] = Field(default_factory=list)
    asset_ids: List[int] = Field(default_factory=list)
    title: Optional[str] = None
    project_id: Optional[int] = None


class CreateSetResponse(BaseModel):
    """Response when creating a set."""
    media_id: int
    asset_id: int
    file_path: str
    title: str
    item_count: int


@router.post("/api/media/sets", response_model=CreateSetResponse)
async def create_set_from_media(
    request: CreateSetRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Create a .stimmaset.json file from selected media items.

    The set manifest is staged privately and ingested into managed storage.
    Paths are relative when items are in the same folder as the set file,
    otherwise absolute paths are used.

    After creation, triggers a rescan to immediately import the set.
    """
    import json
    import os
    from pathlib import Path
    from datetime import datetime as dt

    if bool(request.media_ids) == bool(request.asset_ids):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of media_ids or asset_ids",
        )

    member_assets = []
    if request.asset_ids:
        rows = (
            await session.execute(
                select(Asset, AssetRevision, MediaItem)
                .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
                .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
                .where(
                    Asset.id.in_(request.asset_ids),
                    Asset.state == "active",
                    Asset.deleted_at.is_(None),
                    AssetRevision.deleted_at.is_(None),
                    MediaItem.deleted_at.is_(None),
                    MediaItem.ephemeral_run_id.is_(None),
                )
            )
        ).all()
        rows_by_id = {asset.id: (asset, media) for asset, _, media in rows}
        if any(asset_id not in rows_by_id for asset_id in request.asset_ids):
            raise HTTPException(status_code=404, detail="One or more assets are unavailable")
        ordered_pairs = [rows_by_id[asset_id] for asset_id in request.asset_ids]
        member_assets = [pair[0] for pair in ordered_pairs]
        ordered_items = [pair[1] for pair in ordered_pairs]
    else:
        result = await session.execute(
            select(MediaItem).where(
                MediaItem.id.in_(request.media_ids),
                MediaItem.deleted_at.is_(None),
                MediaItem.ephemeral_run_id.is_(None),
            )
        )
        items = result.scalars().all()
        items_by_id = {item.id: item for item in items}
        ordered_items = [items_by_id[mid] for mid in request.media_ids if mid in items_by_id]
        if len(ordered_items) != len(request.media_ids):
            raise HTTPException(status_code=404, detail="One or more media items are unavailable")
        from asset_association_service import asset_for_media

        # Legacy callers still submit Media ids. Resolve any identities that
        # already exist before inheriting organization from the members.
        member_assets = [
            await asset_for_media(session, item.id) for item in ordered_items
        ]

    # Validate that all items are atomic types (not sets or grids)
    for index, item in enumerate(ordered_items):
        if item.file_format in ('stimmaset.json', 'stimmagrid.json', 'stimmasprite.json'):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot create a set from structured media types (item {item.id} is a {item.file_format})"
            )

    # Validate the project before any file is written
    if request.project_id is not None:
        from project_service import get_project_or_404
        await get_project_or_404(session, request.project_id)

    # Structured output is staged privately before managed ingest.
    import app_dirs
    from core.profile_context import get_current_profile
    profile_id = get_current_profile()
    output_folder = app_dirs.get_managed_staging_dir(profile_id, "generated")

    # Ensure output folder exists
    output_folder.mkdir(parents=True, exist_ok=True)

    # Generate a unique filename
    timestamp = dt.now().strftime("%Y%m%d_%H%M%S")
    base_name = request.title.replace(" ", "_").replace("/", "-")[:50] if request.title else "set"
    filename = f"{base_name}_{timestamp}.stimmaset.json"
    set_file_path = output_folder / filename

    # Ensure unique filename
    counter = 1
    while set_file_path.exists():
        filename = f"{base_name}_{timestamp}_{counter}.stimmaset.json"
        set_file_path = output_folder / filename
        counter += 1

    # Build the set content with paths
    set_items = []
    for item in ordered_items:
        item_path = Path(item.file_path)
        item_folder = item_path.parent

        # Use relative path if in the same folder, otherwise absolute
        if item_folder == output_folder:
            path_str = item_path.name
        else:
            # Check if we can make a reasonable relative path (same root folder tree)
            try:
                rel_path = item_path.relative_to(output_folder)
                path_str = str(rel_path)
            except ValueError:
                # Different folder tree - use absolute path
                path_str = str(item_path)

        set_items.append({
            "asset_id": (
                member_assets[index].id
                if member_assets and member_assets[index] is not None
                else None
            ),
            "path": path_str,
        })

    # Build the set JSON
    set_data = {
        "version": 1,
        "items": set_items
    }
    if request.title:
        set_data["title"] = request.title

    # Write the file
    try:
        with open(set_file_path, 'w', encoding='utf-8') as f:
            json.dump(set_data, f, indent=2)
    except Exception as e:
        log.error(f"Failed to write set file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to create set file: {e}")

    # Read file for hash computation
    import hashlib
    with open(set_file_path, 'rb') as f:
        file_content = f.read()
    file_hash = hashlib.sha256(file_content).hexdigest()

    # Get file stats
    stat_info = set_file_path.stat()

    # Get source IDs for lineage tracking (database relationship)
    source_ids = [item.id for item in ordered_items]

    # Create MediaItem for the set directly (don't rely on rescan)
    # Note: source_inputs is intentionally NOT included in generation_metadata
    # because sets are grouping operations, not transformations. The member
    # items are tracked via record_lineage() for database queries, but we don't
    # display them as "Input Media" in the UI.
    from config_version import get_config_version_manager
    from utils.lineage import record_lineage, propagate_tool_lineage

    set_media_item = MediaItem(
        file_path=str(set_file_path),
        file_hash=file_hash,
        file_size=stat_info.st_size,
        file_format='stimmaset.json',
        created_date=dt.utcfromtimestamp(stat_info.st_ctime),
        modified_date=dt.utcfromtimestamp(stat_info.st_mtime),
        indexed_date=dt.utcnow(),
        metadata_status='completed',
        metadata_processed_at=dt.utcnow(),
        metadata_config_version=get_config_version_manager().get_version('metadata'),
        width=0,
        height=0,
        megapixels=0,
        raw_metadata=json.dumps(set_data),
        generation_metadata=json.dumps({
            'version': 3,
            'task_type': 'set-creation',
            'item_count': len(ordered_items),
            'generated_at': dt.utcnow().isoformat(),
        }),
    )

    session.add(set_media_item)
    await session.flush()
    from core.profile_context import get_current_profile
    from storage_service import stage_managed_media

    await stage_managed_media(
        session,
        media=set_media_item,
        profile_id=get_current_profile(),
        remove_source=True,
    )
    await session.commit()
    await session.refresh(set_media_item)

    # Record lineage from set member items
    await record_lineage(session, set_media_item.id, source_ids, "set-creation")
    await propagate_tool_lineage(session, set_media_item.id, source_ids)

    # A set is an additional root, not an owner or replacement for its members.
    # Give it the union of member project memberships plus the explicit context.
    from project_service import attach_media_to_project
    project_result = await session.execute(
        select(ProjectMedia.project_id)
        .where(ProjectMedia.media_id.in_(source_ids))
        .distinct()
    )
    set_project_ids = {row[0] for row in project_result.all()}
    existing_member_assets = [asset for asset in member_assets if asset is not None]
    if existing_member_assets:
        asset_project_result = await session.execute(
            select(ProjectAsset.project_id)
            .where(
                ProjectAsset.asset_id.in_([asset.id for asset in existing_member_assets]),
                ProjectAsset.deleted_at.is_(None),
            )
            .distinct()
        )
        set_project_ids.update(row[0] for row in asset_project_result.all())
    if request.project_id is not None:
        set_project_ids.add(request.project_id)
    for pid in sorted(set_project_ids):
        await attach_media_to_project(session, pid, set_media_item.id)

    # User-selected members stand on their own and are linked, never owned by
    # this set. This is what enables genuine multiple membership.
    from asset_service import create_asset_from_media
    from container_service import create_container_asset_from_media
    promoted_member_ids = []
    resolved_members = []
    for asset, item in zip(member_assets, ordered_items):
        if asset is None:
            asset = await create_asset_from_media(session, media_id=item.id)
            promoted_member_ids.append(asset.id)
        resolved_members.append(asset)
    member_assets = resolved_members
    # Members this set had to promote are new here; they join its project.
    member_attached = {}
    if request.project_id is not None and promoted_member_ids:
        from project_service import attach_assets_to_projects
        member_attached = await attach_assets_to_projects(
            session, [request.project_id], promoted_member_ids
        )
    set_asset = await create_container_asset_from_media(
        session,
        media_id=set_media_item.id,
        container_type='set',
        members=[{'linked_asset_id': asset.id} for asset in member_assets],
        title=request.title,
        origin_type='manual_set',
    )
    from asset_association_service import mirror_media_associations_to_asset
    await mirror_media_associations_to_asset(
        session, media_id=set_media_item.id, asset_id=set_asset.id
    )
    await session.commit()
    if member_assets:
        from asset_association_service import broadcast_assets_retained

        await broadcast_assets_retained(
            session, [asset.id for asset in member_assets], ws_manager
        )
    from storage_service import cleanup_staged_source

    await cleanup_staged_source(session, media_id=set_media_item.id)

    # Broadcast media_added for the new set
    await ws_manager.broadcast('media_added', {
        'media_id': set_media_item.id,
        'count': 1
    })
    await ws_manager.broadcast('asset_created', {
        'asset_id': set_asset.id,
        'media_id': set_media_item.id,
        'revision_id': set_asset.current_revision_id,
    })
    if member_attached:
        from project_service import broadcast_attached
        await broadcast_attached(session, member_attached)

    log.info(f"Set Asset {set_asset.id} created with linked members: {source_ids}")

    from telemetry import get_telemetry_client
    get_telemetry_client().track("set_created", {
        "count": len(ordered_items),
        "actor": "user",
    }, category="library")

    return CreateSetResponse(
        media_id=set_media_item.id,
        asset_id=set_asset.id,
        file_path=set_media_item.file_path,
        title=request.title or "Untitled Set",
        item_count=len(ordered_items)
    )


# ============================================================================
# IMAGE EDITOR ENDPOINTS
# ============================================================================

IMAGE_EDITOR_TOOL_ID = "builtin:stimma:image-editor"


class SaveEditResponse(BaseModel):
    """Response for saving an edited image."""
    media_id: int
    file_hash: str
    asset_id: int
    revision_id: int


class DiscardEditAutosaveRequest(BaseModel):
    asset_id: int
    base_revision_id: int
    working_document_id: int


class DiscardEditAutosaveResponse(BaseModel):
    discarded: bool
    reason: Optional[str] = None
    asset_id: int
    revision_id: int
    media_id: int


async def _lock_editor_asset(session, asset_id):
    # Serialize the head check with saves and discard. Upload uses a separate
    # transaction, so save takes this lock only after upload returns.
    await session.execute(
        update(Asset).where(Asset.id == asset_id)
        .values(updated_at=Asset.updated_at)
    )
    return await session.get(Asset, asset_id, populate_existing=True)


@router.post(
    "/api/media/discard-edit-autosave",
    response_model=DiscardEditAutosaveResponse,
)
async def discard_empty_edit_autosave(
    request: DiscardEditAutosaveRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Remove a provisional editor head when the stack returns to its base.

    The client only asks for this when no applied stack state remains. The
    server owns the historical half of the decision: a user-saved version is
    never swallowed, while an autosave on an otherwise untouched branch can be
    retired so merely entering (or fully undoing) the editor does not make the
    Asset appear edited.
    """
    import image_stack_service as stack_service
    from asset_service import retire_autosave_revision
    from database import WorkingDocument

    asset = await _lock_editor_asset(session, request.asset_id)
    if (
        asset is None
        or asset.deleted_at is not None
        or asset.state != "active"
        or asset.current_revision_id is None
    ):
        raise HTTPException(status_code=404, detail="Asset not found")

    document = await session.get(WorkingDocument, request.working_document_id)
    if (
        document is None
        or document.deleted_at is not None
        or document.editor_type != stack_service.EDITOR_TYPE
        or document.asset_id != asset.id
    ):
        raise HTTPException(status_code=404, detail="Stack document not found")

    base = await session.get(AssetRevision, request.base_revision_id)
    if (
        base is None
        or base.deleted_at is not None
        or base.asset_id != asset.id
        or document.base_revision_id != base.id
    ):
        raise HTTPException(status_code=400, detail="Invalid base Revision")

    head = await session.get(AssetRevision, asset.current_revision_id)
    if head is None or head.deleted_at is not None:
        raise HTTPException(status_code=409, detail="The Asset head is unavailable")
    if not head.autosave or head.parent_revision_id != base.id:
        raise HTTPException(status_code=409, detail="The Asset has newer changes")

    # A print whose controls changed under an empty stack is still a change.
    from core.profile_context import get_current_profile
    stored = await stack_service.read_document(stack_service.document_dir(document, get_current_profile()))
    stored_base = (stored or {}).get("base") if isinstance(stored, dict) else None
    if isinstance(stored_base, dict) and stored_base.get("media_id") not in (None, base.primary_media_id):
        return DiscardEditAutosaveResponse(
            discarded=False,
            reason="print_base",
            asset_id=asset.id,
            revision_id=head.id,
            media_id=head.primary_media_id,
        )

    saved_version_id = await session.scalar(
        select(AssetRevision.id).where(
            AssetRevision.asset_id == asset.id,
            AssetRevision.id != base.id,
            AssetRevision.id != head.id,
            AssetRevision.autosave.is_(False),
            AssetRevision.deleted_at.is_(None),
        ).limit(1)
    )
    if saved_version_id is not None:
        return DiscardEditAutosaveResponse(
            discarded=False,
            reason="saved_versions",
            asset_id=asset.id,
            revision_id=head.id,
            media_id=head.primary_media_id,
        )

    asset.current_revision_id = base.id
    asset.updated_at = datetime.utcnow()
    await retire_autosave_revision(session, head)
    await session.commit()

    await ws_manager.broadcast(
        "asset_current_revision_changed",
        {
            "asset_id": asset.id,
            "revision_id": base.id,
            "media_id": base.primary_media_id,
        },
    )
    return DiscardEditAutosaveResponse(
        discarded=True,
        asset_id=asset.id,
        revision_id=base.id,
        media_id=base.primary_media_id,
    )


@router.post("/api/media/save-edit", response_model=SaveEditResponse)
async def save_edited_image(
    file: UploadFile,
    source_media_id: int = Form(...),
    asset_id: int = Form(...),
    save_as_new: bool = Form(False),
    marker_ids: Optional[str] = Form(None),
    autosave: bool = Form(False),
    base_revision_id: Optional[int] = Form(None),
    working_document_id: int = Form(...),
    stack_summary: Optional[str] = Form(None),
    project_id: Optional[int] = Form(None),
    stack_document_json: Optional[str] = Form(None, alias="stack_document"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Commit an edited image as a Revision, or as a new Asset for Save As New.

    Save As New puts the new Asset in every live project of the source Asset,
    plus ``project_id`` when given.

    ``autosave`` commits are made on leaving the editor so the Asset always
    shows its current edit state. Consecutive commits from the same base
    coalesce by replacing the mutable autosave head, while Save promotes that
    same Revision in place. An autosave never branches: if something else
    advanced the Asset past the stack's lineage,
    it declines with 409 rather than silently taking the head.

    This endpoint:
    1. Validates the source media exists
    2. Uploads the edited image via UploadService
    3. Records lineage with task_type="image-to-image"
    4. Returns the new media item ID and file hash

    ``working_document_id`` identifies the stack document, already persisted as
    a directory. ``stack_summary`` records the ops that were enabled at save
    time. Saving advances the Asset head but not the working document's base:
    the stack is a composition over the Revision it was authored against.

    ``stack_document`` is the document the file was rendered from. When its
    base is a print, the new version records it, so the print's controls stay
    reachable and a control change can replay the edits over a new render.
    """
    from upload_service import UploadService, UploadError
    from utils.lineage import (
        build_inherited_lineage_trace,
        propagate_tool_lineage,
        record_lineage,
    )
    import json

    # Verify source media exists
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == source_media_id)
    )
    source_item = result.scalars().first()
    if not source_item:
        raise HTTPException(status_code=404, detail=f"Source asset {source_media_id} not found")

    if project_id is not None:
        from project_service import get_project_or_404
        await get_project_or_404(session, project_id)

    selected_marker_ids: list[int] = []
    if marker_ids:
        if not save_as_new:
            raise HTTPException(
                status_code=400,
                detail="Markers can only be applied when saving as a new Asset",
            )
        try:
            selected_marker_ids = list(dict.fromkeys(
                int(value.strip())
                for value in marker_ids.split(",")
                if value.strip()
            ))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid marker IDs") from exc
        if selected_marker_ids:
            existing_marker_ids = set(await session.scalars(
                select(Marker.id).where(Marker.id.in_(selected_marker_ids))
            ))
            if existing_marker_ids != set(selected_marker_ids):
                raise HTTPException(status_code=400, detail="Invalid marker IDs")

    parsed_stack_document = None
    if stack_document_json:
        try:
            parsed_stack_document = json.loads(stack_document_json)
        except (json.JSONDecodeError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid stack document JSON") from exc
        if not isinstance(parsed_stack_document, dict):
            raise HTTPException(status_code=400, detail="Invalid stack document JSON")

    parsed_stack_summary = None
    if stack_summary:
        try:
            parsed_stack_summary = json.loads(stack_summary)
        except (json.JSONDecodeError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid stack summary JSON") from exc

    import image_stack_service as stack_service
    from database import WorkingDocument
    stack_document = await session.get(WorkingDocument, working_document_id)
    if (
        stack_document is None
        or stack_document.deleted_at is not None
        or stack_document.editor_type != stack_service.EDITOR_TYPE
    ):
        raise HTTPException(status_code=404, detail="Stack document not found")
    source_asset = await session.get(Asset, asset_id)
    if source_asset is None:
        raise HTTPException(status_code=404, detail="Target Asset not found")
    if source_asset.state != "active":
        raise HTTPException(status_code=400, detail="Source Asset is unavailable")
    if stack_document.asset_id != source_asset.id:
        raise HTTPException(
            status_code=400,
            detail="Stack document does not belong to the target Asset",
        )
    source_revision = await session.get(
        AssetRevision, source_asset.current_revision_id
    )
    if source_revision is None:
        raise HTTPException(status_code=400, detail="Source Asset has no current Revision")

    # Read file content
    try:
        file_content = await file.read()
    except Exception as e:
        log.error(f"Failed to read uploaded file: {e}")
        raise HTTPException(status_code=400, detail="Failed to read uploaded file")

    # Upload via UploadService
    try:
        upload_service = UploadService()
        media_item, file_path = await upload_service.upload_file(
            file_content,
            file.filename or f"edited_{source_media_id}.png",
            materialize_asset=False,
        )
    except UploadError as e:
        log.error(f"Upload error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"Unexpected upload error: {e}")
        raise HTTPException(status_code=500, detail="Failed to save edited image")

    # Record exact Media lineage, commit Asset versioning, and persist the
    # non-destructive WorkingDocument. Any failure leaves the upload under its
    # provisional owner for reconciliation rather than ownerless.
    try:
        source_asset = await _lock_editor_asset(session, asset_id)
        if source_asset is None or source_asset.state != "active":
            raise HTTPException(status_code=409, detail="Source Asset is unavailable")
        source_revision = await session.get(
            AssetRevision, source_asset.current_revision_id, populate_existing=True
        )
        db_media_item = await session.get(MediaItem, media_item.id)
        if not db_media_item:
            raise RuntimeError(f"Media item {media_item.id} not found after upload")

        from database import AssetSnapshot, MediaOwner

        # Entering the editor is a use of the Asset. The frontend clears this
        # when the editor opens; repeat it transactionally on save so every
        # editor client honors the same retention boundary.
        from asset_association_service import clear_asset_expiration
        await clear_asset_expiration(session, source_asset.id)

        parent_revision = source_revision
        if base_revision_id is not None:
            requested_parent = await session.get(AssetRevision, base_revision_id)
            if (
                requested_parent is None
                or requested_parent.asset_id != source_asset.id
                or requested_parent.deleted_at is not None
            ):
                raise HTTPException(status_code=400, detail="Invalid base Revision")
            parent_revision = requested_parent

        mutable_autosave = None
        if not save_as_new:
            head = source_revision
            # Saves from a stack are authored from the stack's base, so an
            # editor-made head that shares this commit's parent (or IS the
            # parent) is this document's own lineage. Anything else got there
            # some other way.
            same_lineage = head.id == parent_revision.id
            if not same_lineage and head.parent_revision_id == parent_revision.id:
                if head.autosave:
                    same_lineage = True
                else:
                    head_media = await session.get(MediaItem, head.primary_media_id)
                    same_lineage = (
                        head_media is not None
                        and head_media.tool_id == IMAGE_EDITOR_TOOL_ID
                    )
            # A print's controls changed elsewhere: that head is this same
            # stack replayed over a new render of the print, so it is this
            # document's lineage too, though never a head to replace in place.
            replaceable = same_lineage
            if not same_lineage:
                from core.profile_context import get_current_profile as _profile
                from scalable_image_bundle import load_print_edits
                head_edits = await load_print_edits(session, head.primary_media_id, _profile())
                same_lineage = (
                    head_edits is not None
                    and head_edits.working_document_id == stack_document.id
                )
            if autosave and not same_lineage:
                raise HTTPException(
                    status_code=409,
                    detail="The Asset has newer changes",
                )
            if head.autosave and replaceable:
                mutable_autosave = head

        await record_lineage(
            session=session,
            media_id=db_media_item.id,
            source_media_ids=[source_media_id],
            task_type="image-to-image"
        )
        db_media_item.tool_id = IMAGE_EDITOR_TOOL_ID
        await propagate_tool_lineage(session, db_media_item.id, [source_media_id], own_tool_id=IMAGE_EDITOR_TOOL_ID)

        # Set generation_metadata for lineage display in frontend. The op-stack
        # editor also records which ops actually ran, following the chains
        # discipline — enabled steps only, volatile ids stripped client-side —
        # so Remix's config-from-media keeps working on editor-made versions.
        from generation_metadata import dump_generation_metadata
        db_media_item.generation_metadata = dump_generation_metadata(
            task_type="image-to-image",
            source="stimma",
            tool_id=IMAGE_EDITOR_TOOL_ID,
            parameters={"stack": parsed_stack_summary} if parsed_stack_summary else None,
            source_inputs=[{
                "media_id": source_media_id,
                "role": "source_image",
            }],
            lineage_trace=build_inherited_lineage_trace(source_item),
        )

        from asset_service import (
            commit_revision,
            create_asset_from_media,
            create_asset_snapshot,
            create_working_document,
            update_autosave_revision,
        )
        displaced_media = []
        if save_as_new:
            target_asset = await create_asset_from_media(
                session,
                media_id=db_media_item.id,
                origin_type="editor_save_as_new",
                origin_id=str(source_asset.id),
                idempotency_key=f"editor-output:{db_media_item.id}:new-asset",
            )
            committed_revision = await session.get(
                AssetRevision, target_asset.current_revision_id
            )
            from project_service import attach_media_to_projects, live_project_ids_for_asset
            new_asset_project_ids = await live_project_ids_for_asset(session, source_asset.id)
            if project_id is not None and project_id not in new_asset_project_ids:
                new_asset_project_ids.append(project_id)
            await attach_media_to_projects(session, new_asset_project_ids, db_media_item.id)
            if selected_marker_ids:
                from asset_association_service import set_asset_marker
                for marker_id in selected_marker_ids:
                    await set_asset_marker(
                        session,
                        asset_id=target_asset.id,
                        marker_id=marker_id,
                        add=True,
                    )
        else:
            if mutable_autosave is not None:
                displaced_media.append(mutable_autosave.primary_media_id)
                committed_revision = await update_autosave_revision(
                    session,
                    revision=mutable_autosave,
                    media_id=db_media_item.id,
                    note="Edit autosave" if autosave else "Image editor save",
                    idempotency_key=f"editor-output:{db_media_item.id}:revision",
                    autosave=autosave,
                )
            else:
                committed_revision = await commit_revision(
                    session,
                    asset_id=source_asset.id,
                    media_id=db_media_item.id,
                    parent_revision_id=parent_revision.id,
                    note="Edit autosave" if autosave else "Image editor save",
                    idempotency_key=f"editor-output:{db_media_item.id}:revision",
                    autosave=autosave,
                )
            target_asset = source_asset

        if not save_as_new:
            # The stack keeps its own document AND its base.
            #
            # Save emits a rasterized Revision; it does not re-parent the
            # composition. Advancing the base here pointed the stack at its own
            # output while every op stayed in place, so the next render applied
            # the whole stack a second time on top of a frame that already had
            # it — the edits appeared doubled, and hiding or deleting a step no
            # longer removed anything, because its effect was baked into what
            # the stack was now sitting on.
            document = stack_document
        else:
            # Save As New forks the working document with the asset.
            document = await create_working_document(
                session,
                asset_id=target_asset.id,
                editor_type=stack_document.editor_type,
                base_revision_id=committed_revision.id,
            )
        from core.profile_context import get_current_profile
        existing_source_snapshot = await session.scalar(
            select(AssetSnapshot).where(
                AssetSnapshot.owner_kind == "working_document",
                AssetSnapshot.owner_id == str(document.id),
                AssetSnapshot.role == "source",
                AssetSnapshot.deleted_at.is_(None),
            )
        )
        snapshot_media_id = (
            existing_source_snapshot.media_id if existing_source_snapshot else None
        )
        if snapshot_media_id is None:
            from storage_service import ensure_durable_snapshot_media
            durable_source = await ensure_durable_snapshot_media(
                session,
                media=source_item,
                profile_id=get_current_profile(),
            )
            snapshot_media_id = durable_source.id

        await create_asset_snapshot(
            session,
            owner_kind="working_document",
            owner_id=document.id,
            media_id=snapshot_media_id,
            source_asset_id=source_asset.id,
            source_revision_id=parent_revision.id,
            role="source",
        )
        await create_asset_snapshot(
            session,
            owner_kind="revision",
            owner_id=committed_revision.id,
            media_id=snapshot_media_id,
            source_asset_id=source_asset.id,
            source_revision_id=parent_revision.id,
            role="editor_source",
        )
        # A fork starts from its newly committed Revision. The original stack
        # keeps the base its composition was authored against.
        if save_as_new:
            document.base_revision_id = committed_revision.id

        # Edits over a print keep the print: the version records its stack, so
        # a control change can re-render the base and replay the edits. A new
        # asset starts from the flattened pixels with a stack of its own.
        stack_base = (parsed_stack_document or {}).get("base") if not save_as_new else None
        if (
            isinstance(stack_base, dict)
            and not stack_base.get("payload_ref")
            and stack_base.get("media_id") == source_media_id
        ):
            from scalable_image_bundle import attach_print_edits, print_source_summary
            if await print_source_summary(session, source_media_id, get_current_profile()) is not None:
                payloads = await asyncio.to_thread(
                    stack_service.snapshot_payloads,
                    stack_service.document_dir(stack_document, get_current_profile()),
                    parsed_stack_document,
                )
                await attach_print_edits(
                    session,
                    media=db_media_item,
                    profile_id=get_current_profile(),
                    print_media_id=source_media_id,
                    working_document_id=stack_document.id,
                    document=parsed_stack_document,
                    payloads=payloads,
                )

        provisional_owners = list(await session.scalars(
            select(MediaOwner).where(
                MediaOwner.media_id == db_media_item.id,
                MediaOwner.root_kind == "upload",
                MediaOwner.root_id == str(db_media_item.id),
                MediaOwner.deleted_at.is_(None),
            )
        ))
        for owner in provisional_owners:
            await session.delete(owner)
        if displaced_media:
            from delete_operations import queue_released_media
            await queue_released_media(session, displaced_media)
        if not autosave:
            from media_actions import EDITED, record_media_action
            await record_media_action(
                session, EDITED, media_id=source_media_id, asset_id=source_asset.id,
                detail={"result_media_id": db_media_item.id, "save_as_new": save_as_new},
            )
        await session.commit()
        if snapshot_media_id != source_media_id:
            try:
                from storage_service import cleanup_staged_source
                await cleanup_staged_source(session, media_id=snapshot_media_id)
            except Exception as exc:
                log.warning(
                    f"Deferred editor snapshot-source cleanup: {type(exc).__name__}"
                )

    except Exception as e:
        await session.rollback()
        log.error(f"Failed to commit editor Revision: {e}", exc_info=True)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Failed to commit edited Revision") from e

    await ws_manager.broadcast(
        "asset_created" if save_as_new else "asset_current_revision_changed",
        {
            "asset_id": target_asset.id,
            "revision_id": committed_revision.id,
            "media_id": media_item.id,
        },
    )
    if save_as_new:
        from project_service import broadcast_project_assets_changed
        for pid in new_asset_project_ids:
            await broadcast_project_assets_changed(
                pid,
                asset_ids=[target_asset.id],
                media_ids=[media_item.id],
                action="added",
            )

    return SaveEditResponse(
        media_id=media_item.id,
        file_hash=media_item.file_hash,
        asset_id=target_asset.id,
        revision_id=committed_revision.id,
    )


# ============================================================================
# SET/GRID MANAGEMENT
# ============================================================================

@router.post("/api/media/{media_id}/explode")
async def explode_set_or_grid(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Compatibility alias for exploding a uniquely mapped container Asset."""
    from database import AssetRevision

    revision = await session.scalar(
        select(AssetRevision).where(
            AssetRevision.primary_media_id == media_id,
            AssetRevision.deleted_at.is_(None),
        )
    )
    if revision is None:
        raise HTTPException(
            status_code=409,
            detail="Media is not uniquely mapped to a container Asset",
        )
    from container_service import explode_container
    from project_service import (
        attach_assets_to_projects,
        broadcast_attached,
        live_project_ids_for_asset,
    )

    container_project_ids = await live_project_ids_for_asset(session, revision.asset_id)
    promoted_asset_ids = await explode_container(
        session, asset_id=revision.asset_id
    )
    attached = await attach_assets_to_projects(
        session, container_project_ids, promoted_asset_ids
    )
    await session.commit()
    await broadcast_attached(session, attached)
    await ws_manager.broadcast(
        "asset_trashed", {"asset_id": revision.asset_id}
    )
    if promoted_asset_ids:
        await ws_manager.broadcast(
            "assets_created", {"asset_ids": promoted_asset_ids}
        )
    return {
        "success": True,
        "asset_id": revision.asset_id,
        "asset_ids": promoted_asset_ids,
        "exploded_count": len(promoted_asset_ids),
    }


# ============================================================================
# LIBRARY MANAGEMENT ENDPOINTS (Markers, Tags, Collections, Delete/Trash)
# ============================================================================

# ===== MARKERS =====
