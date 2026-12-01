"""Integration tests for the additive Asset/Revision/Media foundation."""

from datetime import datetime

import pytest
from sqlalchemy import delete, select, text

from asset_service import (
    AssetServiceError,
    acquire_media_owner,
    clear_snapshot_source_bindings,
    commit_revision,
    create_asset_from_media,
    create_asset_snapshot,
    create_working_document,
)
from database import (
    AssetRevision,
    AssetSnapshot,
    DeleteOperation,
    DeleteOperationItem,
    MediaOwner,
)
from delete_operations import (
    DependentEditorSnapshotError,
    RetainedMediaError,
    _assert_no_surviving_legacy_editor_snapshots,
    _batch_scrub_references,
    create_delete_operation,
    retry_delete_operation,
)
from tests.helpers.media import create_media_item


@pytest.mark.asyncio
async def test_runtime_connections_enforce_foreign_keys(db_session):
    async with db_session() as session:
        assert await session.scalar(text("PRAGMA foreign_keys")) == 1


@pytest.mark.asyncio
async def test_corrupt_legacy_editor_sidecar_fails_privacy_delete_closed(
    db_session, tmp_path
):
    async with db_session() as session:
        source = await create_media_item(session, file_path=tmp_path / "source.png")
        edited_path = tmp_path / "edited.png"
        edited = await create_media_item(session, file_path=edited_path)
        edited.has_editor_sidecar = True
        (tmp_path / "edited.png.stimmaedit.json").write_text(
            '{"project":{"imageDataUrl":"data:image/png;base64,c2VjcmV0"}',
            encoding="utf-8",
        )
        await session.commit()

        with pytest.raises(DependentEditorSnapshotError):
            await _assert_no_surviving_legacy_editor_snapshots(
                session,
                [source.id],
            )


@pytest.mark.asyncio
async def test_promoting_media_creates_one_asset_revision_and_owner(db_session):
    async with db_session() as session:
        media = await create_media_item(session, file_format="png")

        asset = await create_asset_from_media(
            session,
            media_id=media.id,
            origin_type="tool_result",
            origin_id="run-1",
            idempotency_key="promote-run-1",
        )
        await session.commit()

        revision = await session.get(AssetRevision, asset.current_revision_id)
        owner = await session.scalar(
            select(MediaOwner).where(
                MediaOwner.media_id == media.id,
                MediaOwner.deleted_at.is_(None),
            )
        )
        assert asset.asset_type == "image"
        assert revision is not None
        assert revision.revision_number == 1
        assert revision.primary_media_id == media.id
        assert owner is not None
        assert owner.root_kind == "asset_revision"
        assert owner.root_id == str(revision.id)

        retried = await create_asset_from_media(session, media_id=media.id)
        assert retried.id == asset.id


@pytest.mark.asyncio
async def test_saving_from_an_old_revision_creates_a_branch_and_makes_it_current(db_session):
    async with db_session() as session:
        first_media = await create_media_item(session, file_format="png")
        second_media = await create_media_item(session, file_format="png")
        branch_media = await create_media_item(session, file_format="png")
        asset = await create_asset_from_media(session, media_id=first_media.id)
        first_revision_id = asset.current_revision_id

        second = await commit_revision(
            session,
            asset_id=asset.id,
            media_id=second_media.id,
        )
        branch = await commit_revision(
            session,
            asset_id=asset.id,
            media_id=branch_media.id,
            parent_revision_id=first_revision_id,
        )
        await session.commit()

        assert second.parent_revision_id == first_revision_id
        assert branch.parent_revision_id == first_revision_id
        assert branch.revision_number == 3
        assert asset.current_revision_id == branch.id


@pytest.mark.asyncio
async def test_editor_snapshot_survives_source_binding_tombstone(db_session):
    async with db_session() as session:
        source_media = await create_media_item(session, file_format="png")
        document_media = await create_media_item(session, file_format="png")
        source = await create_asset_from_media(session, media_id=source_media.id)
        document_asset = await create_asset_from_media(session, media_id=document_media.id)
        working_document = await create_working_document(
            session,
            asset_id=document_asset.id,
            editor_type="image",
        )

        snapshot = await create_asset_snapshot(
            session,
            owner_kind="working_document",
            owner_id=working_document.id,
            media_id=source_media.id,
            source_asset_id=source.id,
            source_revision_id=source.current_revision_id,
            role="layer",
            position=0,
        )
        await session.commit()

        cleared = await clear_snapshot_source_bindings(
            session,
            source_asset_id=source.id,
        )
        await session.commit()
        await session.refresh(snapshot)

        owner = await session.scalar(
            select(MediaOwner).where(
                MediaOwner.root_kind == "asset_snapshot",
                MediaOwner.root_id == str(snapshot.id),
                MediaOwner.deleted_at.is_(None),
            )
        )
        assert cleared == 1
        assert snapshot.source_asset_id is None
        assert snapshot.source_revision_id is None
        assert snapshot.media_id == source_media.id
        assert owner is not None
        assert owner.media_id == source_media.id


@pytest.mark.asyncio
async def test_snapshot_slot_cannot_silently_change_media(db_session):
    async with db_session() as session:
        base_media = await create_media_item(session, file_format="png")
        other_media = await create_media_item(session, file_format="png")
        asset = await create_asset_from_media(session, media_id=base_media.id)

        await create_asset_snapshot(
            session,
            owner_kind="revision",
            owner_id=asset.current_revision_id,
            media_id=base_media.id,
            role="input",
        )
        with pytest.raises(AssetServiceError, match="different Media"):
            await create_asset_snapshot(
                session,
                owner_kind="revision",
                owner_id=asset.current_revision_id,
                media_id=other_media.id,
                role="input",
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_legacy_delete_worker_fails_closed_for_asset_owned_media(db_session):
    async with db_session() as session:
        media = await create_media_item(session, file_format="png")
        await create_asset_from_media(session, media_id=media.id)
        await session.commit()

        with pytest.raises(RetainedMediaError, match="retained by a live root"):
            await _batch_scrub_references(session, [media.id])
        await session.rollback()


@pytest.mark.asyncio
async def test_delete_queue_barrier_blocks_new_media_owner(db_session):
    async with db_session() as session:
        media = await create_media_item(session, file_format="png")
        operation = await create_delete_operation(
            session,
            profile_id="default",
            kind="single",
            media_items=[media],
        )
        operation_id = operation.id
        media_id = media.id

        with pytest.raises(AssetServiceError, match="Media is unavailable"):
            await acquire_media_owner(
                session,
                media_id=media.id,
                root_kind="asset_snapshot",
                root_id="late-owner",
                role="snapshot",
            )
        await session.rollback()

        # Keep the module-scoped test DB clean without running the background
        # worker; the assertion above is the queue/owner serialization boundary.
        media = await session.get(type(media), media_id)
        media.deletion_pending_at = None
        await session.execute(
            delete(DeleteOperationItem).where(
                DeleteOperationItem.operation_id == operation_id
            )
        )
        operation = await session.get(DeleteOperation, operation_id)
        await session.delete(operation)
        await session.commit()


@pytest.mark.asyncio
async def test_retrying_historical_failed_operation_reinstates_barrier(db_session):
    async with db_session() as session:
        media = await create_media_item(session, file_format="png")
        media.deleted_at = datetime.utcnow()
        operation = await create_delete_operation(
            session,
            profile_id="default",
            kind="single",
            media_items=[media],
        )
        item = await session.get(DeleteOperationItem, (operation.id, media.id))
        operation.status = "failed"
        operation.failed_items = 1
        item.state = "failed"
        media.deletion_pending_at = None
        await session.commit()

        await retry_delete_operation(session, operation.id)
        await session.refresh(media)
        assert media.deletion_pending_at is not None

        # Leave the shared module DB clean without running the worker.
        media.deletion_pending_at = None
        await session.delete(operation)
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["zip", "json", "py", "pdf", "txt", "html", "unknown", ""])
async def test_unsupported_payload_cannot_be_asset_or_revision(db_session, fmt):
    async with db_session() as session:
        image = await create_media_item(session)
        asset = await create_asset_from_media(session, media_id=image.id)
        before = asset.current_revision_id
        loose = await create_media_item(session, file_format=fmt)
        with pytest.raises(AssetServiceError, match="Unsupported library asset format"):
            await create_asset_from_media(session, media_id=loose.id, asset_type="image")
        with pytest.raises(AssetServiceError, match="Unsupported library asset format"):
            await commit_revision(session, asset_id=asset.id, media_id=loose.id)
        assert asset.current_revision_id == before
        assert await session.scalar(select(AssetRevision).where(
            AssetRevision.primary_media_id == loose.id)) is None


@pytest.mark.asyncio
async def test_keyed_acquisition_refreshes_a_cached_owner_after_release(db_session):
    async with db_session() as stale:
        media = await create_media_item(stale)
        args = dict(media_id=media.id, root_kind="upload", root_id="shared", role="result",
                    idempotency_key="cached-owner")
        cached = await acquire_media_owner(stale, **args)
        await stale.commit()
        async with db_session() as writer:
            owner = await writer.get(MediaOwner, cached.id)
            owner.deleted_at = datetime.utcnow()
            await writer.commit()
        assert cached.deleted_at is None
        await acquire_media_owner(stale, **args)
        await stale.commit()
        async with db_session() as check:
            assert (await check.get(MediaOwner, cached.id)).deleted_at is None
