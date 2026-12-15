"""Finalize generated Media according to invocation-specific disposition."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from asset_association_service import mirror_media_associations_to_asset
from asset_service import (
    AssetServiceError,
    acquire_media_owner,
    commit_revision,
    create_asset_from_media,
    infer_asset_type,
)
from database import Asset, GenerationJob, MediaItem


VALID_OUTPUT_DISPOSITIONS = frozenset({'asset', 'revision', 'context', 'container_member', 'ephemeral'})


def validate_output_disposition(
    disposition: str,
    context_kind: str | None,
    context_id: str | None,
) -> None:
    if disposition not in VALID_OUTPUT_DISPOSITIONS:
        raise AssetServiceError(f"Invalid output disposition: {disposition}")
    needs_context = disposition in {'revision', 'context', 'container_member'}
    if needs_context and (not context_kind or not context_id):
        raise AssetServiceError(f"{disposition} output requires a context root")
    if disposition == 'revision' and context_kind != 'asset':
        raise AssetServiceError("revision output must name an Asset")
    if not needs_context and (context_kind or context_id):
        raise AssetServiceError(f"{disposition} output cannot have a context root")


async def finalize_generation_output(
    session: AsyncSession,
    *,
    job: GenerationJob,
    media: MediaItem,
    expires_at: datetime | None = None,
    output_index: int = 0,
) -> int | None:
    """Create exactly one durable root for a completed generated Media."""
    suffix = f":output:{output_index}" if output_index else ""
    disposition = 'ephemeral' if media.ephemeral_run_id else (job.output_disposition or 'asset')
    context_kind = job.output_context_kind
    context_id = job.output_context_id
    if disposition == 'ephemeral':
        return None
    validate_output_disposition(disposition, context_kind, context_id)

    if disposition == 'revision':
        # The first output becomes the named Asset's next version. When that
        # can't happen (the Asset went away, or the output is a different
        # kind of thing), the result is kept as a new Asset instead.
        if output_index == 0:
            asset_id = await _commit_as_revision(session, int(context_id), media)
            if asset_id is not None:
                job.result_asset_id = asset_id
                await session.flush()
                return asset_id
        disposition = 'asset'

    if disposition == 'asset':
        asset = await create_asset_from_media(
            session,
            media_id=media.id,
            origin_type='generation_job',
            origin_id=str(job.id),
            idempotency_key=f'generation-job:{job.id}:asset{suffix}',
            expires_at=expires_at,
        )
        await mirror_media_associations_to_asset(
            session, media_id=media.id, asset_id=asset.id
        )
        if output_index == 0:
            job.result_asset_id = asset.id
        await session.flush()
        return asset.id

    await acquire_media_owner(
        session,
        media_id=media.id,
        root_kind=context_kind,
        root_id=context_id,
        role='result' if disposition == 'context' else 'embedded_candidate',
        idempotency_key=f'generation-job:{job.id}:{disposition}{suffix}',
    )
    return None


async def _commit_as_revision(
    session: AsyncSession, asset_id: int, media: MediaItem
) -> int | None:
    from container_service import CONTAINER_TYPES

    asset = await session.get(Asset, asset_id)
    if (
        asset is None
        or asset.state != 'active'
        or asset.deleted_at is not None
        or asset.asset_type in CONTAINER_TYPES
        or asset.asset_type != infer_asset_type(media)
    ):
        return None
    try:
        await commit_revision(session, asset_id=asset.id, media_id=media.id)
    except AssetServiceError:
        return None
    return asset.id
