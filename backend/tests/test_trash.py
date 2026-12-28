"""
Tests for the trash API endpoints.

Tests cover:
- Soft delete (trash) single and bulk
- Viewing trash contents
- Restore from trash single and bulk
- Permanent delete single, bulk, and empty trash
- WebSocket events for all trash operations
"""

import asyncio
import json
import time
from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text, update
from unittest.mock import patch

from asset_service import create_asset_from_media
from database import (
    Asset,
    Chat,
    ChatItem,
    DeleteOperation,
    DeleteOperationItem,
    GenerationJob,
    ManagedArtifact,
    MediaItem,
    MediaLineage,
    MediaThumbnailCache,
    Tool,
)
from tests.helpers.media import create_test_media, create_media_item
from tests.helpers.ws import MockWebSocketManager


# These tests assert what deletion *does*, not how fast it does it, so the
# deadline only exists to stop a wedged worker from hanging the suite. It used
# to be 5s, which is five ticks of the worker's own 1s idle poll — thin enough
# that a loaded CI runner losing the SQLite writer race a couple of times reads
# as a correctness failure. Waiting longer costs nothing when the test passes:
# the loop returns the moment the status flips.
DELETE_OPERATION_TIMEOUT = 30.0


async def wait_for_delete_operation(
    client: AsyncClient, operation_id: int, timeout: float = DELETE_OPERATION_TIMEOUT
):
    started = asyncio.get_running_loop().time()
    deadline = started + timeout
    last: dict | None = None
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/delete-operations/{operation_id}")
        assert response.status_code == 200
        last = response.json()
        if last["status"] in {"completed", "failed"}:
            return last
        await asyncio.sleep(0.05)

    # Say where it got to. "Did not finish in time" is indistinguishable between
    # a slow runner and a worker that stalled on item 3 of 40, and the next
    # person to see this failure should not have to guess which.
    elapsed = asyncio.get_running_loop().time() - started
    if last is None:
        detail = "never returned a payload"
    else:
        detail = (
            f"last status={last.get('status')!r} "
            f"processed={last.get('processed_items')}/{last.get('total_items')} "
            f"rate={last.get('rate_items_per_sec')} error={last.get('error')!r}"
        )
    raise AssertionError(
        f"Delete operation {operation_id} did not finish within {elapsed:.1f}s — {detail}"
    )


async def wait_for_delete_operations(client: AsyncClient, payload: dict):
    operations = payload.get("operations") or []
    if not operations and payload.get("operation"):
        operations = [payload["operation"]]
    return [
        await wait_for_delete_operation(client, operation["id"])
        for operation in operations
    ]


async def create_trashable_media(session, **kwargs):
    """Create Media with the Asset root required by the Trash lifecycle."""
    media = await create_media_item(session, **kwargs)
    await create_asset_from_media(session, media_id=media.id)
    return media


class TestSoftDelete:
    """Tests for soft delete (trash) operations."""

    async def test_soft_delete_single(self, client: AsyncClient, seeded_media):
        """Test soft deleting a single media item."""
        media_id = seeded_media[0].id

        response = await client.delete(f"/api/media/{media_id}")
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "success"
        assert "trash" in data["message"].lower()

    async def test_soft_delete_nonexistent(self, client: AsyncClient):
        """Test soft deleting a media item that doesn't exist."""
        response = await client.delete("/api/media/99999")
        assert response.status_code == 404

    async def test_legacy_media_delete_trashes_asset_without_deleting_payload(
        self, client: AsyncClient, db_session
    ):
        """Compatibility callers must obey canonical Asset trash semantics."""
        async with db_session() as session:
            media = await create_media_item(
                session, file_path="/tmp/asset-backed-trash.png"
            )
            asset = await create_asset_from_media(session, media_id=media.id)
            media_id = media.id
            asset_id = asset.id
            await session.commit()

        response = await client.delete(f"/api/media/{media_id}")
        assert response.status_code == 200

        async with db_session() as session:
            trashed_asset = await session.get(Asset, asset_id)
            retained_media = await session.get(MediaItem, media_id)
            assert trashed_asset.state == "trashed"
            assert trashed_asset.deleted_at is not None
            assert retained_media.deleted_at is None

    async def test_soft_delete_already_deleted(self, client: AsyncClient, seeded_media):
        """Test soft deleting an already deleted item returns error."""
        media_id = seeded_media[0].id

        # Delete first time
        await client.delete(f"/api/media/{media_id}")

        # Try to delete again
        response = await client.delete(f"/api/media/{media_id}")
        assert response.status_code == 400
        assert "already" in response.json()["detail"].lower()

    async def test_soft_delete_removes_from_listing(self, client: AsyncClient, seeded_media):
        """Test that soft deleted items don't appear in media listing."""
        media_id = seeded_media[0].id

        # Get initial count
        initial_response = await client.get("/api/media")
        initial_count = initial_response.json()["total"]

        # Delete
        await client.delete(f"/api/media/{media_id}")

        # Verify removed from listing
        after_response = await client.get("/api/media")
        assert after_response.json()["total"] == initial_count - 1

        item_ids = [item["id"] for item in after_response.json()["items"]]
        assert media_id not in item_ids

    async def test_bulk_soft_delete(self, client: AsyncClient, seeded_media):
        """Test bulk soft delete of multiple items."""
        media_ids = [m.id for m in seeded_media[:3]]

        response = await client.post(
            "/api/media/batch/delete",
            json={"media_ids": media_ids}
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "success"
        assert data["deleted"] == 3
        assert data["total"] == 3
        assert data["errors"] == []

    async def test_bulk_soft_delete_partial_success(self, client: AsyncClient, seeded_media):
        """Test bulk delete with some invalid IDs."""
        valid_id = seeded_media[0].id
        invalid_id = 99999

        response = await client.post(
            "/api/media/batch/delete",
            json={"media_ids": [valid_id, invalid_id]}
        )
        assert response.status_code == 200

        data = response.json()
        assert data["deleted"] == 1
        assert len(data["errors"]) == 1
        assert data["errors"][0]["media_id"] == invalid_id


class TestTrashListing:
    """Tests for GET /api/trash endpoint."""

    async def test_trash_empty(self, client: AsyncClient):
        """Test listing trash when empty."""
        # Empty trash first (may have items from previous tests)
        delete_response = await client.delete("/api/trash")
        await wait_for_delete_operations(client, delete_response.json())

        response = await client.get("/api/trash")
        assert response.status_code == 200

        data = response.json()
        assert data["items"] == []
        assert data["total"] == 0

    async def test_trash_with_items(self, client: AsyncClient, seeded_media):
        """Test listing trash with deleted items."""
        media_id = seeded_media[0].id

        # Delete item
        await client.delete(f"/api/media/{media_id}")

        # Check trash
        response = await client.get("/api/trash")
        assert response.status_code == 200

        data = response.json()
        assert data["total"] >= 1
        item_ids = [item["id"] for item in data["items"]]
        assert media_id in item_ids

    async def test_trash_pagination(self, client: AsyncClient, seeded_media):
        """Test trash listing pagination."""
        # Delete multiple items
        for media in seeded_media[:4]:
            await client.delete(f"/api/media/{media.id}")

        # Get first page
        response = await client.get("/api/trash", params={"page": 1, "page_size": 2})
        assert response.status_code == 200

        data = response.json()
        assert len(data["items"]) == 2
        assert data["total"] >= 4


class TestRestore:
    """Tests for restore from trash operations."""

    async def test_restore_single(self, client: AsyncClient, seeded_media):
        """Test restoring a single item from trash."""
        media_id = seeded_media[0].id

        # Delete first
        await client.delete(f"/api/media/{media_id}")

        # Verify in trash
        trash_response = await client.get("/api/trash")
        assert media_id in [item["id"] for item in trash_response.json()["items"]]

        # Restore
        response = await client.post(f"/api/trash/{media_id}/restore")
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "success"

        # Verify back in media listing
        media_response = await client.get("/api/media")
        assert media_id in [item["id"] for item in media_response.json()["items"]]

        # Verify not in trash
        trash_response2 = await client.get("/api/trash")
        assert media_id not in [item["id"] for item in trash_response2.json()["items"]]

    async def test_restore_nonexistent(self, client: AsyncClient):
        """Test restoring a media item that doesn't exist."""
        response = await client.post("/api/trash/99999/restore")
        assert response.status_code == 404

    async def test_restore_not_deleted(self, client: AsyncClient, seeded_media):
        """Test restoring an item that's not in trash."""
        media_id = seeded_media[0].id

        response = await client.post(f"/api/trash/{media_id}/restore")
        assert response.status_code == 400
        assert "not deleted" in response.json()["detail"].lower()

    async def test_bulk_restore(self, client: AsyncClient, seeded_media):
        """Test bulk restore from trash."""
        media_ids = [m.id for m in seeded_media[:3]]

        # Delete all
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        # Restore all
        response = await client.post(
            "/api/trash/batch/restore",
            json={"media_ids": media_ids}
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "success"
        assert data["restored"] == 3

        # Verify all back in listing
        media_response = await client.get("/api/media")
        listed_ids = [item["id"] for item in media_response.json()["items"]]
        for mid in media_ids:
            assert mid in listed_ids

    async def test_bulk_restore_partial_success(self, client: AsyncClient, seeded_media):
        """Test bulk restore with some items not in trash."""
        deleted_id = seeded_media[0].id
        not_deleted_id = seeded_media[1].id

        # Only delete one
        await client.delete(f"/api/media/{deleted_id}")

        # Try to restore both
        response = await client.post(
            "/api/trash/batch/restore",
            json={"media_ids": [deleted_id, not_deleted_id]}
        )
        assert response.status_code == 200

        data = response.json()
        assert data["restored"] == 1
        assert len(data["errors"]) == 1


class TestPermanentDelete:
    """Tests for permanent delete operations."""

    async def test_permanent_delete_single(self, client: AsyncClient, seeded_media):
        """Test permanently deleting a single item from trash."""
        media_id = seeded_media[0].id

        # Soft delete first
        await client.delete(f"/api/media/{media_id}")

        # Permanently delete
        response = await client.delete(f"/api/trash/{media_id}")
        assert response.status_code == 202

        data = response.json()
        assert data["status"] == "accepted"
        operation = await wait_for_delete_operation(client, data["operation"]["id"])
        assert operation["status"] == "completed"

        # Verify gone from trash
        trash_response = await client.get("/api/trash")
        assert media_id not in [item["id"] for item in trash_response.json()["items"]]

        # Verify can't fetch directly
        get_response = await client.get(f"/api/media/{media_id}")
        assert get_response.status_code == 404

    async def test_media_deletion_status_endpoint(
        self, client: AsyncClient, seeded_media
    ):
        media_id = seeded_media[0].id
        live = await client.get(f"/api/deletion-status/media/{media_id}")
        assert live.json()["status"] == "live"

        await client.delete(f"/api/media/{media_id}")
        trashed = await client.get(f"/api/deletion-status/media/{media_id}")
        assert trashed.json()["status"] == "trashed"

        await client.post(f"/api/trash/{media_id}/restore")

    async def test_successful_delete_scrubs_work_manifest(
        self, client: AsyncClient, db_session, seeded_media
    ):
        """Completed operations retain aggregate progress, not deleted locators."""
        media_id = seeded_media[0].id
        await client.delete(f"/api/media/{media_id}")
        response = await client.delete(f"/api/trash/{media_id}")
        operation_id = response.json()["operation"]["id"]
        operation = await wait_for_delete_operation(client, operation_id)
        assert operation["status"] == "completed"

        async with db_session() as session:
            rows = (
                await session.execute(
                    select(DeleteOperationItem).where(
                        DeleteOperationItem.operation_id == operation_id
                    )
                )
            ).scalars().all()
            assert rows == []

    async def test_artifact_delete_failure_remains_failed_and_retryable(
        self, client: AsyncClient, db_session, seeded_media
    ):
        media_id = seeded_media[0].id
        await client.delete(f"/api/media/{media_id}")

        with patch(
            "delete_operations.TrashService.permanently_delete",
            side_effect=PermissionError("sensitive path must not enter operation error"),
        ):
            response = await client.delete(f"/api/trash/{media_id}")
            operation_id = response.json()["operation"]["id"]
            operation = await wait_for_delete_operation(client, operation_id)

        assert operation["status"] == "failed"
        assert operation["deleted_items"] == 0
        assert operation["failed_items"] == 1

        async with db_session() as session:
            # Logical deletion committed before unlink, so a rollback/crash can
            # never resurrect a live row pointing at missing bytes.
            assert await session.get(MediaItem, media_id) is None
            row = await session.get(DeleteOperationItem, (operation_id, media_id))
            assert row is not None
            assert row.state == "unlink_failed"
            assert row.last_error == "permanent deletion failed"
            assert "sensitive path" not in row.last_error

        retried = await client.post(
            f"/api/delete-operations/{operation_id}/retry"
        )
        assert retried.status_code == 202
        completed = await wait_for_delete_operation(client, operation_id)
        assert completed["status"] == "completed"

    async def test_unlink_retry_does_not_target_reused_media_id(
        self, client: AsyncClient, db_session, tmp_path
    ):
        source = tmp_path / "original.png"
        source.write_bytes(b"original")
        async with db_session() as session:
            media = await create_media_item(session, file_path=source)
            asset = await create_asset_from_media(session, media_id=media.id)
            media_id = media.id
            asset_id = asset.id
            await session.commit()

        trashed = await client.delete(f"/api/assets/{asset_id}")
        assert trashed.status_code == 200
        with patch(
            "delete_operations.TrashService.permanently_delete",
            side_effect=PermissionError("denied"),
        ):
            response = await client.delete(f"/api/assets/{asset_id}/permanent")
            assert response.status_code == 202
            operation_id = response.json()["operation"]["id"]
            failed = await wait_for_delete_operation(client, operation_id)
        assert failed["status"] == "failed"

        replacement_path = tmp_path / "replacement.png"
        replacement_path.write_bytes(b"replacement")
        async with db_session() as session:
            replacement = MediaItem(
                id=media_id,
                file_path=str(replacement_path),
                file_hash="replacement-hash",
                file_size=11,
                file_format="png",
                width=1,
                height=1,
                megapixels=0.000001,
                indexed_date=datetime.now(),
            )
            session.add(replacement)
            await session.flush()
            await create_asset_from_media(session, media_id=replacement.id)
            await session.commit()

        mock_ws = MockWebSocketManager()
        with patch("delete_operations.ws_manager", mock_ws):
            retried = await client.post(
                f"/api/delete-operations/{operation_id}/retry"
            )
            assert retried.status_code == 202
            completed = await wait_for_delete_operation(client, operation_id)
        assert completed["status"] == "completed"
        assert mock_ws.get_broadcasts("media_permanently_deleted") == []
        assert replacement_path.exists()
        async with db_session() as session:
            assert await session.get(MediaItem, media_id) is not None

    async def test_thumbnail_failure_preserves_cache_locator_for_retry(
        self, client: AsyncClient, db_session, seeded_media, tmp_path
    ):
        media_id = seeded_media[0].id
        thumbnail = tmp_path / "thumb.webp"
        thumbnail.write_bytes(b"thumb")
        async with db_session() as session:
            session.add(MediaThumbnailCache(media_id=media_id, cache_path=str(thumbnail)))
            await session.commit()

        await client.delete(f"/api/media/{media_id}")
        with patch("delete_operations.Path.unlink", side_effect=PermissionError("denied")):
            response = await client.delete(f"/api/trash/{media_id}")
            operation = await wait_for_delete_operation(
                client, response.json()["operation"]["id"]
            )

        assert operation["status"] == "failed"
        async with db_session() as session:
            assert await session.get(MediaThumbnailCache, (media_id, str(thumbnail))) is None
            assert await session.get(MediaItem, media_id) is None
            manifest = await session.get(
                DeleteOperationItem, (operation["id"], media_id)
            )
            assert str(thumbnail) in json.loads(manifest.thumbnail_paths)

        retried = await client.post(
            f"/api/delete-operations/{operation['id']}/retry"
        )
        assert retried.status_code == 202
        completed = await wait_for_delete_operation(client, operation["id"])
        assert completed["status"] == "completed"
        assert not thumbnail.exists()

    async def test_legacy_editor_dependency_blocks_source_deletion(
        self, client: AsyncClient, db_session, tmp_path
    ):
        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "source.png")
            edited = await create_trashable_media(session, file_path=tmp_path / "edited.png")
            edited.has_editor_sidecar = True
            sidecar = tmp_path / "edited.png.stimmaedit.json"
            sidecar.write_text(
                json.dumps({
                    "version": 1,
                    "source_media_id": source.id,
                    "project": {"imageDataUrl": "data:image/png;base64,c2VjcmV0"},
                }),
                encoding="utf-8",
            )
            source_artifact = tmp_path / "source-proxy.webp"
            source_artifact.write_bytes(b"proxy")
            session.add(
                ManagedArtifact(
                    owner_kind="media",
                    owner_id=str(source.id),
                    media_id=source.id,
                    artifact_kind="proxy",
                    locator=str(source_artifact),
                )
            )
            await session.commit()
            source_id = source.id

        await client.delete(f"/api/media/{source_id}")
        response = await client.delete(f"/api/trash/{source_id}")
        operation = await wait_for_delete_operation(
            client, response.json()["operation"]["id"]
        )

        assert operation["status"] == "failed"
        async with db_session() as session:
            assert await session.get(MediaItem, source_id) is not None
        assert sidecar.exists()
        assert source_artifact.exists()
        async with db_session() as session:
            artifact = await session.scalar(
                select(ManagedArtifact).where(
                    ManagedArtifact.media_id == source_id
                )
            )
            assert artifact.owner_kind == "media"

        # Asset identity deletion is already final; the failed cleanup remains
        # retryable, but there is no Asset root to restore. Cancel the synthetic
        # failed operation so it does not pollute later module-scoped tests.
        restore = await client.post(f"/api/trash/{source_id}/restore")
        assert restore.status_code == 409
        async with db_session() as session:
            source = await session.get(MediaItem, source_id)
            source.deletion_pending_at = None
            await session.execute(
                delete(DeleteOperationItem).where(
                    DeleteOperationItem.operation_id == operation["id"]
                )
            )
            failed_operation = await session.get(DeleteOperation, operation["id"])
            await session.delete(failed_operation)
            await session.commit()
        restore = await client.post(f"/api/trash/{source_id}/restore")
        assert restore.status_code == 409

    async def test_deleting_source_and_dependent_edit_together_succeeds(
        self, client: AsyncClient, db_session, tmp_path
    ):
        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "source-all.png")
            edited = await create_trashable_media(session, file_path=tmp_path / "edited-all.png")
            edited.has_editor_sidecar = True
            sidecar = tmp_path / "edited-all.png.stimmaedit.json"
            sidecar.write_text(
                json.dumps({
                    "version": 1,
                    "source_media_id": source.id,
                    "project": {"imageDataUrl": "data:image/png;base64,c2VjcmV0"},
                }),
                encoding="utf-8",
            )
            await session.commit()
            media_ids = [source.id, edited.id]

        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})
        response = await client.post(
            "/api/trash/batch/delete", json={"media_ids": media_ids}
        )
        operations = await wait_for_delete_operations(client, response.json())
        failed = [operation for operation in operations if operation["status"] == "failed"]
        completed = [operation for operation in operations if operation["status"] == "completed"]
        assert failed == []
        assert sum(operation["deleted_items"] for operation in completed) == 2
        assert not sidecar.exists()

    async def test_permanent_delete_not_in_trash(self, client: AsyncClient, seeded_media):
        """Test permanently deleting an item not in trash fails."""
        media_id = seeded_media[0].id

        response = await client.delete(f"/api/trash/{media_id}")
        assert response.status_code == 400
        assert "not in trash" in response.json()["detail"].lower()

    async def test_permanent_delete_nonexistent(self, client: AsyncClient):
        """Test permanently deleting nonexistent item."""
        response = await client.delete("/api/trash/99999")
        assert response.status_code == 404

    async def test_bulk_permanent_delete(self, client: AsyncClient, seeded_media):
        """Test bulk permanent delete from trash."""
        media_ids = [m.id for m in seeded_media[:3]]

        # Soft delete all
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        # Permanently delete all
        response = await client.post(
            "/api/trash/batch/delete",
            json={"media_ids": media_ids}
        )
        assert response.status_code == 202

        data = response.json()
        assert data["status"] == "accepted"
        assert data["accepted"] == 3
        operations = await wait_for_delete_operations(client, data)
        assert sum(operation["deleted_items"] for operation in operations) == 3

        # Verify trash is empty of these items
        trash_response = await client.get("/api/trash")
        trash_ids = [item["id"] for item in trash_response.json()["items"]]
        for mid in media_ids:
            assert mid not in trash_ids

    async def test_empty_trash(self, client: AsyncClient, seeded_media):
        """Test emptying entire trash."""
        media_ids = [m.id for m in seeded_media[:3]]

        # Soft delete all
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        # Verify items in trash
        trash_before = await client.get("/api/trash")
        assert trash_before.json()["total"] >= 3

        # Empty trash
        response = await client.delete("/api/trash")
        assert response.status_code == 202

        data = response.json()
        assert data["status"] == "accepted"
        operations = await wait_for_delete_operations(client, data)
        assert data["accepted"] >= 3
        assert all(operation["status"] == "completed" for operation in operations)

        # Verify trash is empty
        trash_after = await client.get("/api/trash")
        assert trash_after.json()["total"] == 0

    async def test_empty_already_empty_trash(self, client: AsyncClient):
        """Test emptying an already empty trash."""
        response = await client.delete("/api/trash")
        assert response.status_code == 202

        data = response.json()
        assert data["accepted"] == 0
        assert "empty" in data["message"].lower()

    async def test_permanent_delete_drops_generation_job(self, client: AsyncClient, db_session, tmp_path):
        """Permanent delete must remove the GenerationJob row so the prompt/params
        leave no trace and don't show up as a ghost tile in the queue.

        Also verifies that a sibling batch job whose ``batch_output_set_id`` points
        at the deleted aggregator set keeps its own row but has the dangling
        reference nulled out.
        """
        async with db_session() as session:
            result_media = await create_trashable_media(session, file_path=tmp_path / "gen.png")
            set_media = await create_trashable_media(session, file_path=tmp_path / "batch.stimmaset.json")

            session.add(GenerationJob(
                status="completed",
                task_type="text-to-image",
                generator_type="test",
                generator_name="test",
                model_name="test",
                parameters=json.dumps({"prompt": "top secret prompt", "seed": 42}),
                folder_path=str(tmp_path),
                result_media_id=result_media.id,
            ))
            # Sibling in same batch, points at the set as its aggregator output.
            sibling = GenerationJob(
                status="completed",
                task_type="text-to-image",
                generator_type="test",
                generator_name="test",
                model_name="test",
                parameters=json.dumps({"prompt": "sibling"}),
                folder_path=str(tmp_path),
                result_media_id=None,
                batch_id="batch-1",
                batch_output_set_id=set_media.id,
            )
            session.add(sibling)
            await session.commit()
            await session.refresh(sibling)
            sibling_id = sibling.id

        # Permanently delete both the generated image and the aggregator set.
        await client.delete(f"/api/media/{result_media.id}")
        await client.delete(f"/api/media/{set_media.id}")
        op_response = await client.post(
            "/api/trash/batch/delete",
            json={"media_ids": [result_media.id, set_media.id]},
        )
        assert op_response.status_code == 202
        operations = await wait_for_delete_operations(client, op_response.json())
        assert all(operation["status"] == "completed" for operation in operations)

        async with db_session() as session:
            # Job row tied to the deleted result must be gone — params included.
            remaining = (
                await session.execute(
                    select(GenerationJob).where(GenerationJob.result_media_id == result_media.id)
                )
            ).scalars().all()
            assert remaining == []

            # Sibling batch job survives but its dangling aggregator ref is nulled.
            sibling_refreshed = await session.get(GenerationJob, sibling_id)
            assert sibling_refreshed is not None
            assert sibling_refreshed.batch_output_set_id is None


class TestDeleteProgressSummary:
    """Profile-wide progress aggregation in Asset units."""

    async def test_bulk_delete_queues_one_operation_per_asset(self, client: AsyncClient, seeded_media):
        media_ids = [m.id for m in seeded_media[:3]]
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        response = await client.post(
            "/api/trash/batch/delete", json={"media_ids": media_ids}
        )
        assert response.status_code == 202
        data = response.json()
        operations = data["operations"]
        assert len(operations) == 3
        await wait_for_delete_operations(client, data)

    async def test_summary_tracks_global_asset_queue(self, client: AsyncClient, db_session):
        from delete_operations import get_delete_progress_summary

        now = datetime.utcnow()
        async with db_session() as session:
            await session.execute(
                update(DeleteOperation)
                .where(
                    DeleteOperation.profile_id == "default",
                    DeleteOperation.kind == "asset",
                    DeleteOperation.status == "completed",
                )
                .values(status="superseded", updated_at=now)
            )
            # Failed operations are inert, so the global queue can be asserted
            # without racing the worker. Trigger sources and Media counts do
            # not affect the Asset counter.
            queue = [
                DeleteOperation(
                    kind="asset", profile_id="default",
                    status="failed", current_phase="failed",
                    total_items=5, claimed_items=5, processed_items=5,
                    deleted_items=3, failed_items=2,
                    started_at=now, updated_at=now, completed_at=now,
                ),
                DeleteOperation(
                    kind="asset", profile_id="default",
                    status="completed", current_phase="completed",
                    total_items=10, claimed_items=10, processed_items=10,
                    deleted_items=10, failed_items=0,
                    started_at=now, updated_at=now, completed_at=now,
                ),
                # A completed prior queue has already been retired.
                DeleteOperation(
                    kind="asset", profile_id="default",
                    status="superseded", current_phase="completed",
                    total_items=100, claimed_items=100, processed_items=100,
                    deleted_items=100, failed_items=0,
                    started_at=now, updated_at=now, completed_at=now,
                ),
                # Chat privacy cleanup is not an Asset deletion.
                DeleteOperation(
                    kind="chat", profile_id="default", status="failed",
                    current_phase="failed", total_items=20, claimed_items=20,
                    processed_items=20, deleted_items=20, failed_items=1,
                    started_at=now, updated_at=now, completed_at=now,
                ),
            ]
            session.add_all(queue)
            await session.commit()
            operation_ids = [operation.id for operation in queue]

        try:
            async with db_session() as session:
                summary = await get_delete_progress_summary(session, "default")
            assert summary is not None
            assert summary["status"] == "failed"
            assert summary["total_assets"] == 2
            assert summary["processed_assets"] == 2
            assert summary["failed_assets"] == 1

            response = await client.get("/api/delete-operations/active")
            assert response.status_code == 200
            payload = response.json()
            assert payload["summary"]["total_assets"] == 2
            assert payload["operation"] is not None
        finally:
            async with db_session() as session:
                await session.execute(
                    delete(DeleteOperation).where(
                        DeleteOperation.id.in_(operation_ids)
                    )
                )
                await session.commit()

    async def test_retry_failed_endpoint_recovers_queue(
        self, client: AsyncClient, seeded_media
    ):
        media_id = seeded_media[0].id
        await client.delete(f"/api/media/{media_id}")

        with patch(
            "delete_operations.TrashService.permanently_delete",
            side_effect=PermissionError("simulated unlink failure"),
        ):
            response = await client.delete(f"/api/trash/{media_id}")
            operation_id = response.json()["operation"]["id"]
            operation = await wait_for_delete_operation(client, operation_id)
        assert operation["status"] == "failed"

        retried = await client.post("/api/delete-operations/retry-failed")
        assert retried.status_code == 202
        assert retried.json()["retried"] >= 1
        completed = await wait_for_delete_operation(client, operation_id)
        assert completed["status"] == "completed"


class TestTrashWebSocketEvents:
    """Tests for WebSocket events emitted during trash operations."""

    async def test_soft_delete_broadcasts_asset_trashed(self, client: AsyncClient, seeded_media):
        """Test that the compatibility route broadcasts canonical Asset state."""
        media_id = seeded_media[0].id
        mock_ws = MockWebSocketManager()

        with patch("routes.trash.ws_manager", mock_ws):
            response = await client.delete(f"/api/media/{media_id}")
            assert response.status_code == 200

            events = mock_ws.get_broadcasts("asset_trashed")
            assert len(events) >= 1
            assert "asset_id" in events[0][1]

    async def test_bulk_delete_broadcasts_assets_trashed(self, client: AsyncClient, seeded_media):
        """Test that bulk compatibility deletion broadcasts Asset identities."""
        media_ids = [m.id for m in seeded_media[:2]]
        mock_ws = MockWebSocketManager()

        with patch("routes.trash.ws_manager", mock_ws):
            response = await client.post(
                "/api/media/batch/delete",
                json={"media_ids": media_ids}
            )
            assert response.status_code == 200

            events = mock_ws.get_broadcasts("assets_trashed")
            assert len(events) >= 1
            assert len(events[0][1]["asset_ids"]) == 2

    async def test_restore_broadcasts_media_restored(self, client: AsyncClient, seeded_media):
        """Test that restore broadcasts media_restored event."""
        media_id = seeded_media[0].id

        # Soft delete first
        await client.delete(f"/api/media/{media_id}")

        mock_ws = MockWebSocketManager()

        with patch("routes.trash.ws_manager", mock_ws):
            response = await client.post(f"/api/trash/{media_id}/restore")
            assert response.status_code == 200

            events = mock_ws.get_broadcasts("media_restored")
            assert len(events) >= 1
            assert events[0][1]["media_id"] == media_id

    async def test_permanent_delete_broadcasts_event(self, client: AsyncClient, seeded_media):
        """Test that permanent delete broadcasts media_permanently_deleted event."""
        media_id = seeded_media[0].id

        # Soft delete first
        await client.delete(f"/api/media/{media_id}")

        mock_ws = MockWebSocketManager()

        with patch("delete_operations.ws_manager", mock_ws):
            response = await client.delete(f"/api/trash/{media_id}")
            assert response.status_code == 202
            operation = await wait_for_delete_operation(client, response.json()["operation"]["id"])
            assert operation["status"] == "completed"

            events = mock_ws.get_broadcasts("media_permanently_deleted")
            assert len(events) >= 1
            assert media_id in events[0][1]["media_ids"]

    async def test_bulk_permanent_delete_broadcasts_event(self, client: AsyncClient, seeded_media):
        """Test that bulk permanent delete broadcasts media_permanently_deleted event."""
        media_ids = [m.id for m in seeded_media[:2]]

        # Soft delete first
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        mock_ws = MockWebSocketManager()

        with patch("delete_operations.ws_manager", mock_ws):
            response = await client.post(
                "/api/trash/batch/delete",
                json={"media_ids": media_ids}
            )
            assert response.status_code == 202
            operations = await wait_for_delete_operations(client, response.json())
            assert all(operation["status"] == "completed" for operation in operations)

            events = mock_ws.get_broadcasts("media_permanently_deleted")
            assert sum(event[1]["count"] for event in events) == 2

    async def test_empty_trash_broadcasts_event(self, client: AsyncClient, seeded_media):
        """Test that empty trash broadcasts trash_emptied event."""
        media_ids = [m.id for m in seeded_media[:2]]

        # Soft delete first
        await client.post("/api/media/batch/delete", json={"media_ids": media_ids})

        mock_ws = MockWebSocketManager()

        with (
            patch("routes.assets.ws_manager", mock_ws),
            patch("delete_operations.ws_manager", mock_ws),
        ):
            response = await client.delete("/api/trash")
            assert response.status_code == 202
            operations = await wait_for_delete_operations(client, response.json())
            assert all(operation["status"] == "completed" for operation in operations)

            events = mock_ws.get_broadcasts("assets_permanently_deleted")
            assert len(events) >= 1
            assert len(events[0][1]["asset_ids"]) >= 2

    async def test_permanent_delete_scrubs_chat_lineage_and_tool_refs(self, client: AsyncClient, db_session, tmp_path):
        """Permanent delete should rewrite surviving refs to tombstones/nulls."""
        async with db_session() as session:
            chat = Chat(name="Trash Test")
            session.add(chat)
            await session.commit()
            await session.refresh(chat)

            source = await create_trashable_media(session, file_path=tmp_path / "source.png")
            child = await create_media_item(
                session,
                file_path=tmp_path / "child.png",
                generation_metadata=json.dumps({
                    "source_inputs": [{"media_id": source.id, "role": "source_image", "prompt": "secret"}],
                    "lineage_trace": [{"media_id": source.id, "task_type": "image-to-image", "model": "secret-model", "prompt": "secret prompt"}],
                }),
            )
            session.add(MediaLineage(media_id=child.id, source_media_id=source.id, task_type="image-to-image"))
            session.add(
                ChatItem(
                    chat_id=chat.id,
                    item_type="media_display",
                    media_id=source.id,
                    item_metadata=json.dumps({
                        "attachments": [{"media_id": source.id, "file_path": "/secret/source.png"}],
                        "display_data": {"rows": [{"output": {"media_id": source.id, "status": "complete"}}]},
                    }),
                )
            )
            session.add(Tool(name="Draft", task_type="image-to-image", generator="test", model="test", source_media_id=source.id))
            await session.commit()

        await client.delete(f"/api/media/{source.id}")
        delete_response = await client.delete(f"/api/trash/{source.id}")
        assert delete_response.status_code == 202
        operation = await wait_for_delete_operation(client, delete_response.json()["operation"]["id"])
        assert operation["status"] == "completed"

        async with db_session() as session:
            # Verify generation_metadata tombstoned — keeps media_id + task_type, strips sensitive data
            child_refreshed = await session.get(type(child), child.id)
            metadata = json.loads(child_refreshed.generation_metadata)

            src_input = metadata["source_inputs"][0]
            assert src_input["deleted"] is True
            assert "media_id" not in src_input
            assert src_input["role"] == "source_image"
            assert "prompt" not in src_input  # sensitive data stripped

            trace_entry = metadata["lineage_trace"][0]
            assert trace_entry["deleted"] is True
            assert "media_id" not in trace_entry
            assert trace_entry["task_type"] == "image-to-image"
            assert "model" not in trace_entry  # sensitive data stripped
            assert "prompt" not in trace_entry  # sensitive data stripped

            # Verify MediaLineage source severed
            lineage_rows = (
                await session.execute(select(MediaLineage).where(MediaLineage.media_id == child.id))
            ).scalars().all()
            assert lineage_rows[0].source_media_id is None

            # Verify Tool.source_media_id nulled
            tool = (await session.execute(select(Tool))).scalars().first()
            assert tool.source_media_id is None

            # Verify ChatItem.media_id nulled
            chat_items = (await session.execute(select(ChatItem).where(ChatItem.chat_id == chat.id))).scalars().all()
            assert chat_items[0].media_id is None

            # The JSON blob itself must be rewritten in place — the file_path
            # and any other identifying fields cannot survive on disk under a
            # "permanent delete leaves no trace" promise. The attachment dict
            # should be reduced to a {deleted: True} tombstone (no media_id,
            # no file_path), and similarly for display_data.rows[].output.
            assert "/secret/source.png" not in (chat_items[0].item_metadata or "")
            stored_metadata = json.loads(chat_items[0].item_metadata)
            assert stored_metadata["attachments"][0] == {"deleted": True}
            assert stored_metadata["display_data"]["rows"][0]["output"] == {"deleted": True}

        # Verify the API response continues to surface the tombstone so the
        # client renders chat history correctly after deletion.
        items_response = await client.get(f"/api/chats/{chat.id}/items")
        assert items_response.status_code == 200
        item_metadata = items_response.json()["items"][0]["item_metadata"]
        assert item_metadata["attachments"][0]["deleted"] is True
        assert item_metadata["display_data"]["rows"][0]["output"]["deleted"] is True


class TestLineageTombstoning:
    """Tests for lineage tombstoning during permanent delete."""

    async def test_permanent_delete_scrubs_path_only_lineage(self, client, db_session, tmp_path):
        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "source.png")
            ref = {"file_path": source.file_path, "role": "input_image"}
            other = {"file_path": source.file_path + ".copy", "role": "input_image"}
            child = await create_media_item(session, file_path=tmp_path / "edit.png",
                generation_metadata=json.dumps({
                    "source_inputs": [ref, other],
                    "lineage_trace": [{"source_inputs": [ref]}],
                }))
            for i, entry in enumerate((ref, other)):
                session.add(MediaLineage(media_id=child.id, source_file_path=entry["file_path"],
                                         source_order=i, task_type="image-to-image"))
            await session.commit()

        await client.delete(f"/api/media/{source.id}")
        response = await client.delete(f"/api/trash/{source.id}")
        op = await wait_for_delete_operation(client, response.json()["operation"]["id"])
        assert op["status"] == "completed"
        async with db_session() as session:
            paths = await session.scalars(select(MediaLineage.source_file_path).where(
                MediaLineage.media_id == child.id).order_by(MediaLineage.source_order))
            assert list(paths) == [None, other["file_path"]]
            meta = json.loads((await session.get(MediaItem, child.id)).generation_metadata)
            deleted = {"deleted": True, "role": "input_image"}
            assert meta["source_inputs"] == [deleted, other]
            assert meta["lineage_trace"][0]["source_inputs"] == [deleted]

    @pytest.mark.parametrize("delete_middle_first", [False, True])
    async def test_legacy_snapshots_survive_severed_edges_only_as_tombstones(
        self, client: AsyncClient, db_session, tmp_path, delete_middle_first
    ):
        async with db_session() as session:
            a = await create_trashable_media(session, file_path=tmp_path / "a.png")
            b = await create_trashable_media(session, file_path=tmp_path / "b.png")
            c = await create_media_item(
                session,
                file_path=tmp_path / "c.png",
                generation_metadata=json.dumps({
                    "prompt": "surviving prompt",
                    "lineage_trace": [
                        {"media_id": a.id, "task_type": "text-to-image", "prompt": "secret prompt"},
                        {
                            "media_id": b.id, "task_type": "image-to-image", "prompt": "middle",
                            "parameters": {"_original_input_paths": [a.file_path], "seed": a.id},
                            "source_inputs": [{"media_id": a.id, "role": "input_image", "file_path": "/secret/a.png"}],
                        },
                    ],
                    "source_inputs": [{"media_id": b.id, "role": "input_image"}],
                }),
            )
            session.add(MediaLineage(media_id=b.id, source_media_id=a.id, task_type="image-to-image"))
            session.add(MediaLineage(media_id=c.id, source_media_id=b.id, task_type="image-to-image"))
            await session.commit()

        for mid in ([b.id, a.id] if delete_middle_first else [a.id]):
            await client.delete(f"/api/media/{mid}")
            resp = await client.delete(f"/api/trash/{mid}")
            op = await wait_for_delete_operation(client, resp.json()["operation"]["id"])
            assert op["status"] == "completed"

        async with db_session() as session:
            raw = (await session.get(MediaItem, c.id)).generation_metadata
            assert "secret" not in raw
            meta = json.loads(raw)
            assert meta["prompt"] == "surviving prompt"
            a_step, b_step = meta["lineage_trace"]
            assert a_step == {"deleted": True, "task_type": "text-to-image"}
            if delete_middle_first:
                assert b_step == {"deleted": True, "task_type": "image-to-image"}
            else:
                assert b_step["prompt"] == "middle"
                assert a.file_path not in raw
                assert b_step["parameters"]["seed"] == a.id
                assert b_step["source_inputs"] == [{"deleted": True, "role": "input_image"}]

    async def test_compact_history_preserves_survivors_across_deletion(self, client, db_session, tmp_path):
        from utils.lineage import build_inherited_lineage_trace

        async with db_session() as session:
            parent = None
            ids = []
            for name in ("original", "edit", "final"):
                child = await create_trashable_media(
                    session, file_path=tmp_path / f"{name}.png",
                    generation_metadata=json.dumps({
                        "prompt": name, "task_type": "image-to-image",
                        "lineage_trace": build_inherited_lineage_trace(parent) if parent else [],
                        "source_inputs": [{"media_id": parent.id, "role": "input_image"}] if parent else [],
                    }),
                )
                if parent:
                    session.add(MediaLineage(media_id=child.id, source_media_id=parent.id, task_type="image-to-image"))
                ids.append(child.id)
                parent = child
            await session.commit()
            assert "original" not in child.generation_metadata
            assert len(json.loads(child.generation_metadata)["lineage_trace"]) == 1

        async def history():
            response = await client.post("/api/media/batch-get", json={"media_ids": [child.id]})
            meta = json.loads(response.json()["items"][str(child.id)]["generation_metadata"])
            return ["deleted" if step.get("deleted") else step["prompt"] for step in meta["lineage_trace"]]

        assert await history() == ["original", "edit"]
        for mid, expected in [(ids[1], ["original", "deleted"]), (ids[0], ["deleted", "deleted"])]:
            await client.delete(f"/api/media/{mid}")
            resp = await client.delete(f"/api/trash/{mid}")
            op = await wait_for_delete_operation(client, resp.json()["operation"]["id"])
            assert op["status"] == "completed"
            assert await history() == expected
        async with db_session() as session:
            raw = (await session.get(MediaItem, child.id)).generation_metadata
            assert "media_id" not in raw

    async def test_multi_hop_lineage_tombstone(self, client: AsyncClient, db_session, tmp_path):
        """Delete grandparent A: both child B and grandchild C should have A tombstoned."""
        async with db_session() as session:
            a = await create_trashable_media(session, file_path=tmp_path / "a.png")
            b = await create_media_item(
                session,
                file_path=tmp_path / "b.png",
                generation_metadata=json.dumps({
                    "lineage_trace": [
                        {"media_id": a.id, "task_type": "text-to-image", "prompt": "a-prompt", "model": "a-model"},
                    ],
                    "source_inputs": [{"media_id": a.id, "role": "input_image", "file_path": "/secret/a.png"}],
                }),
            )
            c = await create_media_item(
                session,
                file_path=tmp_path / "c.png",
                generation_metadata=json.dumps({
                    "lineage_trace": [
                        {"media_id": a.id, "task_type": "text-to-image", "prompt": "a-prompt", "model": "a-model"},
                        {"media_id": b.id, "task_type": "image-to-image", "prompt": "b-prompt", "model": "b-model"},
                    ],
                    "source_inputs": [{"media_id": b.id, "role": "input_image"}],
                }),
            )
            session.add(MediaLineage(media_id=b.id, source_media_id=a.id, task_type="text-to-image"))
            session.add(MediaLineage(media_id=c.id, source_media_id=b.id, task_type="image-to-image"))
            await session.commit()

        # Delete A
        await client.delete(f"/api/media/{a.id}")
        resp = await client.delete(f"/api/trash/{a.id}")
        op = await wait_for_delete_operation(client, resp.json()["operation"]["id"])
        assert op["status"] == "completed"

        async with db_session() as session:
            # B: lineage_trace[0] (A) should be tombstoned
            b_meta = json.loads((await session.get(type(b), b.id)).generation_metadata)
            assert b_meta["lineage_trace"][0]["deleted"] is True
            assert "prompt" not in b_meta["lineage_trace"][0]
            assert b_meta["source_inputs"][0]["deleted"] is True
            assert "file_path" not in b_meta["source_inputs"][0]

            # C: lineage_trace[0] (A) tombstoned, lineage_trace[1] (B) untouched
            c_meta = json.loads((await session.get(type(c), c.id)).generation_metadata)
            assert c_meta["lineage_trace"][0]["deleted"] is True
            assert "prompt" not in c_meta["lineage_trace"][0]
            assert c_meta["lineage_trace"][1].get("deleted") is not True  # B is still alive
            assert c_meta["lineage_trace"][1]["prompt"] == "b-prompt"
            # C's source_inputs (B) should be untouched
            assert c_meta["source_inputs"][0]["media_id"] == b.id
            assert "deleted" not in c_meta["source_inputs"][0]

    async def test_inspired_by_tombstone(self, client: AsyncClient, db_session, tmp_path):
        """Delete inspiration source: inspired_by should be tombstoned."""
        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "inspiration.png")
            inspired = await create_media_item(
                session,
                file_path=tmp_path / "inspired.png",
                generation_metadata=json.dumps({
                    "prompt": "my own prompt",
                    "inspired_by": {"media_id": source.id},
                    "lineage_trace": [],
                }),
            )
            session.add(MediaLineage(
                media_id=inspired.id, source_media_id=source.id,
                task_type="text-to-image", relationship_type="inspired",
            ))
            await session.commit()

        await client.delete(f"/api/media/{source.id}")
        resp = await client.delete(f"/api/trash/{source.id}")
        op = await wait_for_delete_operation(client, resp.json()["operation"]["id"])
        assert op["status"] == "completed"

        async with db_session() as session:
            meta = json.loads((await session.get(type(inspired), inspired.id)).generation_metadata)
            assert meta["inspired_by"]["deleted"] is True
            assert "media_id" not in meta["inspired_by"]
            # Own prompt should be untouched
            assert meta["prompt"] == "my own prompt"

    async def test_delete_does_not_affect_unrelated_media(self, client: AsyncClient, db_session, tmp_path):
        """Deleting one item should not touch unrelated items' metadata."""
        async with db_session() as session:
            target = await create_trashable_media(session, file_path=tmp_path / "target.png")
            unrelated = await create_media_item(
                session,
                file_path=tmp_path / "unrelated.png",
                generation_metadata=json.dumps({
                    "prompt": "unrelated prompt",
                    "lineage_trace": [{"media_id": 99999, "task_type": "text-to-image", "prompt": "other"}],
                    "source_inputs": [{"media_id": 99999, "role": "input_image"}],
                }),
            )
            await session.commit()
            original_meta = unrelated.generation_metadata

        await client.delete(f"/api/media/{target.id}")
        resp = await client.delete(f"/api/trash/{target.id}")
        await wait_for_delete_operation(client, resp.json()["operation"]["id"])

        async with db_session() as session:
            refreshed = await session.get(type(unrelated), unrelated.id)
            assert refreshed.generation_metadata == original_meta

    async def test_chat_item_media_id_nulled(self, client: AsyncClient, db_session, tmp_path):
        """ChatItem.media_id FK should be set to NULL when media is deleted."""
        async with db_session() as session:
            chat = Chat(name="Test")
            session.add(chat)
            await session.commit()
            await session.refresh(chat)

            media = await create_trashable_media(session, file_path=tmp_path / "m.png")
            ci = ChatItem(chat_id=chat.id, item_type="assistant_message", media_id=media.id)
            session.add(ci)
            malformed = ChatItem(
                chat_id=chat.id,
                item_type="tool_result",
                tool_args=f'{{"media_id": {media.id}, "secret": "unterminated',
            )
            session.add(malformed)
            await session.commit()
            await session.refresh(ci)
            await session.refresh(malformed)
            ci_id = ci.id
            malformed_id = malformed.id

        await client.delete(f"/api/media/{media.id}")
        resp = await client.delete(f"/api/trash/{media.id}")
        await wait_for_delete_operation(client, resp.json()["operation"]["id"])

        async with db_session() as session:
            refreshed = await session.get(ChatItem, ci_id)
            assert refreshed.media_id is None
            assert (await session.get(ChatItem, malformed_id)).tool_args is None

    async def test_chat_item_json_scrubbed_on_permanent_delete(self, client: AsyncClient, db_session, tmp_path):
        """ChatItem JSON blobs must be rewritten in place when their referenced
        media is permanently deleted — leaving the original filename, file_path,
        or any other identifying field in ``item_metadata`` would violate the
        "delete leaves no trace" promise. The read-time marker continues to
        decorate the response so the chat still renders the tombstone."""
        async with db_session() as session:
            chat = Chat(name="Scrub Test")
            session.add(chat)
            await session.commit()
            await session.refresh(chat)

            media = await create_trashable_media(session, file_path=tmp_path / "m.png")
            original_metadata = {
                "attachments": [{"media_id": media.id, "filename": "m.png"}],
                "display_data": {
                    "rows": [{"output": {"media_id": media.id, "status": "complete"}}],
                },
                "results": [{"media_id": media.id, "score": 0.9}],
            }
            ci = ChatItem(
                chat_id=chat.id,
                item_type="media_display",
                item_metadata=json.dumps(original_metadata),
                media_ids=json.dumps([media.id]),
            )
            session.add(ci)
            await session.commit()
            await session.refresh(ci)
            ci_id = ci.id

        await client.delete(f"/api/media/{media.id}")
        resp = await client.delete(f"/api/trash/{media.id}")
        await wait_for_delete_operation(client, resp.json()["operation"]["id"])

        # DB row is rewritten: every reference to the deleted media collapses
        # to a {deleted: True} tombstone, identifying fields gone.
        async with db_session() as session:
            raw = await session.get(ChatItem, ci_id)
            raw_meta = json.loads(raw.item_metadata)
            assert raw_meta["attachments"][0] == {"deleted": True}
            assert raw_meta["display_data"]["rows"][0]["output"] == {"deleted": True}
            assert raw_meta["results"][0] == {"deleted": True}
            # media_ids column has deleted IDs filtered out
            assert json.loads(raw.media_ids) == []
            # No surviving reference to the original filename anywhere in the blob
            assert "m.png" not in raw.item_metadata

        # API response still surfaces deleted: True for the client renderer.
        items_resp = await client.get(f"/api/chats/{chat.id}/items")
        assert items_resp.status_code == 200
        api_meta = items_resp.json()["items"][0]["item_metadata"]
        assert api_meta["attachments"][0]["deleted"] is True
        assert api_meta["display_data"]["rows"][0]["output"]["deleted"] is True
        assert api_meta["results"][0]["deleted"] is True
        assert items_resp.json()["items"][0]["media_ids"] == []

    @pytest.mark.parametrize("registered", [True, False])
    async def test_permanent_delete_clears_cached_views_and_legacy_image_receipts(
        self, client, db_session, tmp_path, registered
    ):
        from agent_runtime.ledger import Ledger, Receipt
        from database import RuntimeJob

        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "viewed.png")
            cache = tmp_path / "cached-view.jpg"
            cache.write_bytes(b"snapshot")
            if registered:
                session.add(MediaThumbnailCache(media_id=source.id, cache_path=str(cache)))
            chat = Chat(name="viewing")
            session.add(chat)
            await session.flush()
            job = Ledger.new_row(chat.id, 1, "view", "view_image", {"media_id": source.id}, state="done")
            job.receipt = Receipt([{"type": "image", "mimeType": "image/jpeg", "data": "secret-bytes"}],
                                  delivered=True).to_json()
            result = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id="view", tool_result=json.dumps({
                "__view_image__": True, "path": str(cache), "source_path": None if registered else source.file_path,
            }))
            other = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id="other",
                             tool_result=json.dumps({"__view_image__": True, "path": "other.jpg"}))
            session.add_all([job, result, other])
            await session.commit()

        await client.delete(f"/api/media/{source.id}")
        response = await client.delete(f"/api/trash/{source.id}")
        op = await wait_for_delete_operation(client, response.json()["operation"]["id"])
        assert op["status"] == "completed"
        async with db_session() as session:
            saved = await session.get(RuntimeJob, job.id)
            assert "secret-bytes" not in saved.receipt and saved.args_json == "{}"
            assert Receipt.from_json(saved.receipt).delivered
            assert Receipt.from_json(saved.receipt).is_error
            assert json.loads((await session.get(ChatItem, result.id)).tool_result) == {"deleted": True}
            assert (await session.get(ChatItem, other.id)).tool_result == other.tool_result

    @pytest.mark.parametrize("result_format", ["json", "tag", "legacy_cleared"])
    async def test_permanent_delete_scrubs_tool_receipts(
        self, client, db_session, tmp_path, monkeypatch, result_format,
    ):
        import agent.v2.tools.call_tool as ct
        from agent_runtime.dispatch import receipt_from_result
        from agent_runtime.ledger import Ledger, Receipt
        from agent_runtime.tool_calls import serialize_tool_result

        async with db_session() as session:
            source = await create_trashable_media(session, file_path=tmp_path / "output.png")
            chat = Chat(name="tools")
            session.add(chat)
            await session.flush()
            payload = {"media_id": source.id, "path": "workspace/output.png"}

            async def generate(**kwargs):
                return payload

            monkeypatch.setattr(ct, "execute_call_tool", generate)
            result = await ct.call_tool(tool_id="test:tool", parameters={})
            assert result.startswith(f'<result media_id={source.id} workspace_file="output.png" />')
            if result_format == "json":
                result = json.dumps({"output": payload})
            item = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id="generate",
                            tool_result=None if result_format == "legacy_cleared" else serialize_tool_result("call_tool", result))
            use_id = "generate:approved" if result_format == "json" else "generate"
            job = Ledger.new_row(chat.id, 1, use_id, "call_tool", payload, state="done")
            job.receipt = receipt_from_result("call_tool", result).to_json()
            other = Ledger.new_row(chat.id, 1, "other", "call_tool", {}, state="done")
            kept = f"<result media_id={source.id}0 />Kept"
            other.receipt = Receipt.text(kept).to_json()
            unrelated = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id="other", tool_result=kept)
            session.add_all([item, job, other, unrelated])
            await session.commit()

        await client.delete(f"/api/media/{source.id}")
        response = await client.delete(f"/api/trash/{source.id}")
        op = await wait_for_delete_operation(client, response.json()["operation"]["id"])
        assert op["status"] == "completed"
        async with db_session() as session:
            saved = await Ledger.find(session, chat.id, job.tool_use_id)
            assert saved.args_hash == job.args_hash and saved.args_json == "{}"
            replay = Receipt.from_json(saved.receipt)
            assert replay.is_error and not replay.delivered
            assert "media_id" not in saved.receipt and "output.png" not in saved.receipt
            stored = (await session.get(ChatItem, item.id)).tool_result
            if result_format == "legacy_cleared":
                assert stored is None
            else:
                deleted = {"deleted": True}
                assert json.loads(stored) == ({"output": deleted} if result_format == "json" else deleted)
            assert (await session.get(ChatItem, unrelated.id)).tool_result == kept
            assert (await Ledger.find(session, chat.id, "other")).receipt == other.receipt
        async with db_session() as session:
            # The harness may acknowledge a result it read before the delete.
            session.add(job)
            await Ledger.mark_delivered(session, job.id)
            await session.refresh(job)
            delivered = Receipt.from_json(job.receipt)
            assert delivered.delivered and delivered.is_error
            assert "output.png" not in job.receipt

    async def test_bulk_delete_tombstones_all(self, client: AsyncClient, db_session, tmp_path):
        """Bulk deleting multiple parents should tombstone all in one pass."""
        async with db_session() as session:
            a = await create_trashable_media(session, file_path=tmp_path / "a.png")
            b = await create_trashable_media(session, file_path=tmp_path / "b.png")
            child = await create_media_item(
                session,
                file_path=tmp_path / "child.png",
                generation_metadata=json.dumps({
                    "lineage_trace": [
                        {"media_id": a.id, "task_type": "text-to-image", "prompt": "secret-a"},
                        {"media_id": b.id, "task_type": "image-to-image", "prompt": "secret-b"},
                    ],
                    "source_inputs": [
                        {"media_id": a.id, "role": "input_image"},
                        {"media_id": b.id, "role": "input_image"},
                    ],
                }),
            )
            session.add(MediaLineage(media_id=child.id, source_media_id=a.id, source_order=0, task_type="text-to-image"))
            session.add(MediaLineage(media_id=child.id, source_media_id=b.id, source_order=1, task_type="image-to-image"))
            await session.commit()

        # Trash both
        await client.post("/api/media/batch/delete", json={"media_ids": [a.id, b.id]})
        resp = await client.post("/api/trash/batch/delete", json={"media_ids": [a.id, b.id]})
        operations = await wait_for_delete_operations(client, resp.json())
        assert all(operation["status"] == "completed" for operation in operations)

        async with db_session() as session:
            meta = json.loads((await session.get(type(child), child.id)).generation_metadata)
            # Both lineage entries should be tombstoned
            assert meta["lineage_trace"][0]["deleted"] is True
            assert "prompt" not in meta["lineage_trace"][0]
            assert meta["lineage_trace"][1]["deleted"] is True
            assert "prompt" not in meta["lineage_trace"][1]
            # Both source_inputs should be tombstoned
            assert meta["source_inputs"][0]["deleted"] is True
            assert meta["source_inputs"][1]["deleted"] is True


class TestFilteredTrash:
    """Tests for filtered trash listing and filter counts."""

    async def test_filter_trash_by_media_type(self, client: AsyncClient, filtered_trash_media):
        """Test filtering trash by media type."""
        # Filter for images only
        response = await client.get("/api/trash", params={"media_types": "images"})
        assert response.status_code == 200

        data = response.json()
        # Should have 2 images in trash (created by fixture)
        assert data["total"] == 2
        for item in data["items"]:
            assert item["file_format"] in ["png", "jpg", "jpeg", "gif", "webp", "bmp"]

    async def test_filter_trash_by_resolution(self, client: AsyncClient, filtered_trash_media):
        """Test filtering trash by resolution."""
        # Filter for small resolution items
        response = await client.get("/api/trash", params={"resolutions": "small"})
        assert response.status_code == 200

        data = response.json()
        # Should have 2 small items (created by fixture at 100x100)
        assert data["total"] >= 2

    async def test_filter_trash_by_folder(self, client: AsyncClient, filtered_trash_media):
        """Test filtering trash by folder."""
        response = await client.get("/api/trash", params={"folders": "/fake/path"})
        assert response.status_code == 200

        data = response.json()
        # All items have /fake/path prefix
        assert data["total"] >= 2

    async def test_filter_trash_excluded_media_type(self, client: AsyncClient, filtered_trash_media):
        """Test excluding media type in trash filter."""
        # Exclude videos (should only show images)
        response = await client.get("/api/trash", params={"excluded_media_types": "videos"})
        assert response.status_code == 200

        data = response.json()
        # Should not have any videos
        for item in data["items"]:
            assert item["file_format"] not in ["mp4", "webm", "mov", "avi", "mkv", "ogg"]

    async def test_filter_trash_by_prompt(self, client: AsyncClient, filtered_trash_media):
        """Test filtering trash by caption text."""
        response = await client.get("/api/trash", params={"prompt_query": "image"})
        assert response.status_code == 200

        data = response.json()
        # Should match items with "image" in caption
        assert data["total"] >= 1
        for item in data["items"]:
            assert "image" in item["extracted_prompt"].lower()

    async def test_trash_sorting_by_created_date(self, client: AsyncClient, filtered_trash_media):
        """Test sorting trash by created date."""
        # Sort by created_desc
        response = await client.get("/api/trash", params={"sort_by": "created_desc"})
        assert response.status_code == 200

        data = response.json()
        assert len(data["items"]) >= 2

        # Verify items are sorted by created_date descending
        dates = [item.get("created_date") for item in data["items"] if item.get("created_date")]
        if len(dates) >= 2:
            assert dates == sorted(dates, reverse=True)

    async def test_trash_sorting_by_deleted_date(self, client: AsyncClient, filtered_trash_media, db_session):
        from datetime import timedelta
        from pathlib import Path
        from database import AssetRevision

        # Deletion order differs from insertion and file-creation order.
        now = datetime.utcnow()
        async with db_session() as session:
            for item, days in zip(filtered_trash_media[:3], [2, 1, 3]):
                asset = (await session.execute(
                    select(Asset).join(AssetRevision, Asset.current_revision_id == AssetRevision.id)
                    .where(AssetRevision.primary_media_id == item.id)
                )).scalar_one()
                asset.deleted_at = now - timedelta(days=days)
            await session.commit()

        response = await client.get("/api/trash", params={
            "folders": str(Path(filtered_trash_media[0].file_path).parent),
            "sort_by": "deleted_asc",
        })
        assert response.status_code == 200
        assert response.json()["total"] == 3
        assert [item["id"] for item in response.json()["items"]] == [
            filtered_trash_media[i].id for i in [2, 0, 1]
        ]

    async def test_combined_trash_filters(self, client: AsyncClient, filtered_trash_media):
        """Test combining multiple filters on trash."""
        # Filter for images that are small resolution
        response = await client.get("/api/trash", params={
            "media_types": "images",
            "resolutions": "small"
        })
        assert response.status_code == 200

        data = response.json()
        # All items should match both conditions
        for item in data["items"]:
            assert item["file_format"] in ["png", "jpg", "jpeg", "gif", "webp", "bmp"]


class TestTrashFilterCounts:
    async def test_counts_and_active_filter(self, client: AsyncClient, filtered_trash_media):
        from pathlib import Path

        # Each fixture has its own folder, isolating counts from earlier module tests.
        params = {"folders": str(Path(filtered_trash_media[0].file_path).parent)}
        response = await client.get("/api/trash/filter-counts", params=params)
        assert response.status_code == 200
        data = response.json()
        assert {"media_type", "resolution", "folders", "date_ranges"} <= data.keys()
        assert data["media_type"]["images"] == 2
        assert data["media_type"]["videos"] == 1
        assert data["resolution"] == {"small": 2, "medium": 0, "large": 1}
        assert data["date_ranges"] == {
            "2hrs": 1, "24hrs": 2, "72hrs": 3, "7d": 3,
            "30d": 3, "90d": 3, "365d": 3,
        }

        response = await client.get("/api/trash/filter-counts", params={**params, "media_types": "images"})
        assert response.status_code == 200
        filtered = response.json()
        # Media-type facets preview alternatives, but resolution/date counts respect images-only.
        assert filtered["media_type"] == data["media_type"]
        assert filtered["resolution"] == {"small": 2, "medium": 0, "large": 0}
        assert filtered["date_ranges"] == {
            "2hrs": 0, "24hrs": 1, "72hrs": 2, "7d": 2,
            "30d": 2, "90d": 2, "365d": 2,
        }


class TestRestoreTrashedMediaSilently:
    """The flow runtime calls restore_trashed_media_silently from its
    store-hit path so a cache-hit on a trashed asset re-asserts it as live."""

    async def test_restores_trashed_assets_only(self, db_session, seeded_media):
        from asset_service import trash_asset
        from database import AssetRevision
        from flow_runtime.production_evaluators import (
            restore_trashed_media_silently,
        )

        trashed_id = seeded_media[0].id
        live_id = seeded_media[1].id

        async with db_session() as session:
            revision = await session.scalar(
                select(AssetRevision).where(AssetRevision.primary_media_id == trashed_id)
            )
            await trash_asset(session, asset_id=revision.asset_id)
            trashed_asset_id = revision.asset_id
            await session.commit()

        await restore_trashed_media_silently([trashed_id, live_id, 999_999])

        async with db_session() as session:
            assert (await session.get(Asset, trashed_asset_id)).state == "active"
            assert (await session.get(MediaItem, trashed_id)).deleted_at is None
            assert (await session.get(MediaItem, live_id)).deleted_at is None

    async def test_broadcasts_only_when_something_restored(
        self, db_session, seeded_media,
    ):
        from asset_service import trash_asset
        from database import AssetRevision
        from flow_runtime import production_evaluators

        live_id = seeded_media[0].id
        trashed_id = seeded_media[1].id

        async with db_session() as session:
            revision = await session.scalar(
                select(AssetRevision).where(AssetRevision.primary_media_id == trashed_id)
            )
            await trash_asset(session, asset_id=revision.asset_id)
            trashed_asset_id = revision.asset_id
            await session.commit()

        mock_ws = MockWebSocketManager()
        with patch("utils.websocket.ws_manager", mock_ws):
            # No-op: nothing is trashed
            await production_evaluators.restore_trashed_media_silently([live_id])
            assert mock_ws.get_broadcasts("media_bulk_restored") == []

            # Restore: broadcast fires with the actually-restored ID
            await production_evaluators.restore_trashed_media_silently(
                [live_id, trashed_id]
            )
            events = mock_ws.get_broadcasts("media_bulk_restored")
            assert len(events) == 1
            payload = events[0][1]
            assert payload["media_ids"] == [trashed_id]
            assert payload["count"] == 1
            asset_events = mock_ws.get_broadcasts("assets_restored")
            assert asset_events[0][1]["asset_ids"] == [trashed_asset_id]

    async def test_empty_input_is_noop(self):
        from flow_runtime.production_evaluators import (
            restore_trashed_media_silently,
        )
        # Should not raise, should not broadcast.
        await restore_trashed_media_silently([])


class TestSourceFileDeletes:
    """Emptying trash deletes source-folder (external) files from disk."""

    async def _create_external_media(self, session, file_path):
        from storage_service import register_external_media

        media = await create_media_item(session, file_path=file_path)
        await register_external_media(session, media=media)
        asset = await create_asset_from_media(session, media_id=media.id)
        return media, asset

    async def test_permanent_delete_removes_external_file(
        self, client: AsyncClient, db_session, tmp_path
    ):
        source = tmp_path / "watched.png"
        source.write_bytes(b"watched bytes")
        async with db_session() as session:
            media, asset = await self._create_external_media(session, source)
            media_id = media.id
            await session.commit()

        await client.delete(f"/api/media/{media_id}")
        response = await client.delete(f"/api/trash/{media_id}")
        assert response.status_code == 202
        operation = await wait_for_delete_operation(
            client, response.json()["operation"]["id"]
        )
        assert operation["status"] == "completed"
        assert not source.exists()

    async def test_external_path_shared_with_live_row_is_preserved(
        self, client: AsyncClient, db_session, tmp_path
    ):
        # Modified-in-place sources leave an old unavailable Media row sharing
        # its file_path with the live replacement. Deleting the old row must
        # not take the live file with it.
        source = tmp_path / "shared.png"
        source.write_bytes(b"shared bytes")
        async with db_session() as session:
            media, asset = await self._create_external_media(session, source)
            media_id = media.id
            replacement = await create_media_item(session, file_path=source)
            await create_asset_from_media(session, media_id=replacement.id)
            await session.commit()

        await client.delete(f"/api/media/{media_id}")
        response = await client.delete(f"/api/trash/{media_id}")
        assert response.status_code == 202
        operation = await wait_for_delete_operation(
            client, response.json()["operation"]["id"]
        )
        assert operation["status"] == "completed"
        assert source.exists()

    async def test_offline_source_defers_unlink(
        self, client: AsyncClient, db_session, tmp_path
    ):
        from config import FolderConfig, Settings

        offline_root = tmp_path / "unmounted"
        missing_file = offline_root / "gone.png"
        # Create the file only long enough to register it, then take the
        # whole root away to simulate an unmounted volume.
        missing_file.parent.mkdir()
        missing_file.write_bytes(b"external bytes")
        async with db_session() as session:
            media, asset = await self._create_external_media(
                session, missing_file
            )
            media_id = media.id
            await session.commit()
        missing_file.unlink()
        offline_root.rmdir()

        await client.delete(f"/api/media/{media_id}")
        with patch.object(
            Settings,
            "get_folders_for_profile",
            return_value=[FolderConfig(path=str(offline_root))],
        ):
            response = await client.delete(f"/api/trash/{media_id}")
            assert response.status_code == 202
            operation_id = response.json()["operation"]["id"]
            operation = await wait_for_delete_operation(client, operation_id)
            assert operation["status"] == "failed"
            assert operation["last_error"] == "source folder offline"

            async with db_session() as session:
                row = await session.get(
                    DeleteOperationItem, (operation_id, media_id)
                )
                assert row is not None
                assert row.state == "unlink_failed"
                assert row.last_error == "source folder offline"

            # Source comes back online (still without the file): absence is
            # now evidence of deletion, so the retry completes.
            offline_root.mkdir()
            retried = await client.post(
                f"/api/delete-operations/{operation_id}/retry"
            )
            assert retried.status_code == 202
            completed = await wait_for_delete_operation(client, operation_id)
            assert completed["status"] == "completed"

    async def test_deletion_preview_reports_source_file_count(
        self, client: AsyncClient, db_session, tmp_path
    ):
        source = tmp_path / "previewed.png"
        source.write_bytes(b"previewed bytes")
        async with db_session() as session:
            media, asset = await self._create_external_media(session, source)
            asset_id = asset.id
            await session.commit()

        preview = await client.get(f"/api/assets/{asset_id}/deletion-preview")
        assert preview.status_code == 200
        assert preview.json()["source_file_count"] == 1

    async def test_trash_source_file_count(
        self, client: AsyncClient, db_session, tmp_path
    ):
        source = tmp_path / "counted.png"
        source.write_bytes(b"counted bytes")
        async with db_session() as session:
            media, asset = await self._create_external_media(session, source)
            media_id = media.id
            managed = await create_media_item(
                session, file_path=tmp_path / "managed.png"
            )
            await create_asset_from_media(session, media_id=managed.id)
            managed_id = managed.id
            await session.commit()

        empty = await client.get("/api/trash/source-file-count")
        assert empty.json()["count"] == 0

        await client.delete(f"/api/media/{media_id}")
        await client.delete(f"/api/media/{managed_id}")
        counted = await client.get("/api/trash/source-file-count")
        assert counted.json()["count"] == 1


@pytest.mark.asyncio
async def test_delete_worker_stops_before_database_teardown():
    """A subsequent app host must not inherit a live delete worker."""
    import delete_operations

    await delete_operations.ensure_delete_worker_started()
    task = delete_operations._worker_task
    assert task is not None

    await delete_operations.stop_delete_worker()

    assert delete_operations._worker_task is None
    assert task.done()


def test_delete_worker_survives_a_replaced_event_loop():
    """A host that replaces its event loop gets a worker that can idle and be woken."""
    import delete_operations

    async def start_idle_worker():
        await delete_operations.ensure_delete_worker_started()
        task = delete_operations._worker_task
        # Let the worker finish its first pass and park on the wake event.
        await asyncio.sleep(0.2)
        alive = not task.done()
        error = None if alive else task.exception()
        await delete_operations.stop_delete_worker()
        return alive, error

    for _ in range(2):
        alive, error = asyncio.run(start_idle_worker())
        assert alive, f"delete worker died: {error!r}"


@pytest.mark.asyncio
async def test_privacy_wal_checkpoint_retries_without_waiting_for_reader(test_app):
    """A short-lived reader must not consume the delete operation's deadline."""
    from database_registry import get_database_registry
    from delete_operations import _truncate_privacy_wal

    db = get_database_registry().get_database("default")
    async with db.async_engine.connect() as reader:
        reader = await reader.execution_options(isolation_level="AUTOCOMMIT")
        # Establish a snapshot before adding a WAL frame. The open snapshot
        # prevents a truncating checkpoint from completing.
        await reader.exec_driver_sql("BEGIN")
        await reader.exec_driver_sql("SELECT id FROM markers LIMIT 1")
        async with db.async_session_maker() as writer:
            await writer.execute(
                text("UPDATE markers SET color = '#010101' WHERE id = 1")
            )
            await writer.commit()

        started = time.monotonic()
        try:
            assert not await _truncate_privacy_wal(db)
            assert time.monotonic() - started < 1.0
        finally:
            await reader.exec_driver_sql("ROLLBACK")


@pytest.mark.asyncio
async def test_privacy_wal_checkpoint_leaves_pooled_connection_waiting_for_locks(test_app):
    """The checkpoint's no-wait setting must not stay on the connection it returns to the pool."""
    from database_registry import get_database_registry
    from delete_operations import _truncate_privacy_wal

    db = get_database_registry().get_database("default")
    # Leave the checkpoint's connection as the only one the pool can hand out next.
    await db.async_engine.dispose()
    await _truncate_privacy_wal(db)
    async with db.async_engine.connect() as connection:
        busy_timeout = (await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar()
    assert busy_timeout == 30000


# Fixtures specific to this test module

@pytest.fixture
async def seeded_media(db_session):
    """Create Asset-backed payloads for Trash lifecycle tests."""
    async with db_session() as session:
        items = await create_test_media(session, count=5)
        for item in items:
            await create_asset_from_media(session, media_id=item.id)
        await session.commit()
        yield items


@pytest.fixture
async def filtered_trash_media(db_session, client: AsyncClient):
    """Create test media items with various properties and trash them for filter testing."""
    from pathlib import Path
    from datetime import datetime, timedelta
    import uuid

    # Use unique prefix to avoid conflicts with other test runs
    prefix = str(uuid.uuid4())[:8]

    async with db_session() as session:
        items = []

        # Create an image with caption
        item1 = await create_media_item(
            session,
            file_path=Path(f"/fake/path/{prefix}/image1.png"),
            file_format="png",
            width=100,
            height=100,
            extracted_prompt="A test image with red color",
            created_date=datetime.utcnow() - timedelta(hours=36),
        )
        items.append(item1)

        # Create another image with different caption
        item2 = await create_media_item(
            session,
            file_path=Path(f"/fake/path/{prefix}/image2.jpg"),
            file_format="jpg",
            width=200,
            height=200,
            extracted_prompt="A test image with blue color",
            created_date=datetime.utcnow() - timedelta(hours=3),
        )
        items.append(item2)

        # Create a video
        item3 = await create_media_item(
            session,
            file_path=Path(f"/fake/path/{prefix}/video1.mp4"),
            file_format="mp4",
            width=1920,
            height=1080,
            extracted_prompt="A test video",
            created_date=datetime.utcnow() - timedelta(minutes=30),
        )
        items.append(item3)

        # Create a large resolution image (outside trash for comparison)
        item4 = await create_media_item(
            session,
            file_path=Path(f"/fake/path/{prefix}/large.png"),
            file_format="png",
            width=3000,
            height=3000,
            extracted_prompt="Large image",
        )
        items.append(item4)

        for item in items:
            await create_asset_from_media(session, media_id=item.id)
        await session.commit()

    # Trash the first 3 items (not item4)
    for item in items[:3]:
        await client.delete(f"/api/media/{item.id}")

    yield items


async def test_empty_trash_queues_more_assets_than_sqlite_bind_limit(
    client: AsyncClient, db_session
):
    """Empty Trash must queue a Trash larger than SQLite's bound-parameter cap.

    SQLite allows at most 32766 parameters per statement, so any single
    ``IN (...)`` over every trashed Asset fails once Trash grows past that.
    """
    from sqlalchemy import insert

    count = 40_000
    now = datetime.utcnow()
    async with db_session() as session:
        await session.execute(
            insert(Asset),
            [
                {
                    "asset_type": "image",
                    "state": "trashed",
                    "created_at": now,
                    "updated_at": now,
                    "deleted_at": now,
                }
                for _ in range(count)
            ],
        )
        await session.commit()
        trashed = await session.scalar(
            select(text("count(*)")).select_from(Asset).where(Asset.state == "trashed")
        )
        queued_before = await session.scalar(
            select(text("count(*)"))
            .select_from(DeleteOperation)
            .where(DeleteOperation.kind == "asset", DeleteOperation.status == "queued")
        )
    assert trashed >= count

    with patch("delete_operations.ensure_delete_worker_started"):
        response = await client.delete("/api/trash")
    assert response.status_code == 202, response.text
    data = response.json()
    assert data["accepted"] == trashed

    async with db_session() as session:
        remaining = await session.scalar(
            select(text("count(*)")).select_from(Asset).where(Asset.state == "trashed")
        )
        queued = await session.scalar(
            select(text("count(*)"))
            .select_from(DeleteOperation)
            .where(DeleteOperation.kind == "asset", DeleteOperation.status == "queued")
        )
    assert remaining == 0
    assert queued - queued_before == trashed


async def test_asset_queue_checkpoint_completes_more_operations_than_bind_limit(
    test_app, db_session
):
    """The drained-queue checkpoint must finish a 40k-Asset Empty Trash run."""
    from sqlalchemy import insert
    from database_registry import get_database_registry
    import delete_operations

    count = 40_000
    now = datetime.utcnow()
    async with db_session() as session:
        # Start from a drained queue; earlier tests share this database.
        await session.execute(delete(DeleteOperation))
        await session.execute(
            insert(DeleteOperation),
            [
                {
                    "kind": "asset",
                    "profile_id": "default",
                    "status": "checkpointing",
                    "current_phase": "checkpointing",
                    "total_items": 0,
                    "claimed_items": 0,
                    "processed_items": 0,
                    "deleted_items": 0,
                    "failed_items": 0,
                    "updated_at": now,
                }
                for _ in range(count)
            ],
        )
        await session.commit()

    db = get_database_registry().get_database("default")

    async def checkpoint_ok(_db):
        return True

    with patch.object(delete_operations, "_truncate_privacy_wal", checkpoint_ok):
        assert await delete_operations._checkpoint_asset_queue_if_drained(
            db, "default"
        )

    async with db_session() as session:
        completed = await session.scalar(
            select(text("count(*)"))
            .select_from(DeleteOperation)
            .where(DeleteOperation.status == "completed")
        )
    assert completed == count


async def test_permanent_delete_of_selection_chunks_across_in_slices(
    client: AsyncClient, db_session
):
    """Batch permanent delete exceeding SQL_IN_CHUNK_SIZE chunks cleanly across IN lists."""
    from sqlalchemy import insert
    from utils.sql_chunks import SQL_IN_CHUNK_SIZE

    count = SQL_IN_CHUNK_SIZE * 2 + 50
    now = datetime.utcnow()
    async with db_session() as session:
        first_id = (await session.scalar(select(text("max(id)")).select_from(Asset)) or 0) + 1
        await session.execute(
            insert(Asset),
            [
                {
                    "asset_type": "image",
                    "state": "trashed",
                    "created_at": now,
                    "updated_at": now,
                    "deleted_at": now,
                }
                for _ in range(count)
            ],
        )
        await session.commit()
        asset_ids = list(
            await session.scalars(
                select(Asset.id).where(Asset.id >= first_id, Asset.state == "trashed")
            )
        )
    assert len(asset_ids) == count

    with patch("delete_operations.ensure_delete_worker_started"):
        from sqlalchemy import event

        max_binds = 0
        chunked_statements = 0
        sync_engine = db_session.kw["bind"].sync_engine

        def track_binds(_conn, _cursor, statement, parameters, _context, executemany):
            nonlocal max_binds, chunked_statements
            if executemany:
                return
            param_count = len(parameters) if isinstance(parameters, (list, tuple, dict)) else 0
            if param_count > max_binds:
                max_binds = param_count
            if " IN (" in statement.upper() and param_count > 1:
                chunked_statements += 1

        event.listen(sync_engine, "before_cursor_execute", track_binds)
        try:
            response = await client.post(
                "/api/assets/batch/permanent", json={"asset_ids": asset_ids}
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", track_binds)
    assert response.status_code == 202, response.text
    assert response.json()["accepted"] == count
    assert chunked_statements >= 3
    assert max_binds <= SQL_IN_CHUNK_SIZE + 20


@pytest.mark.stress
async def test_permanent_delete_of_selection_larger_than_bind_limit(
    client: AsyncClient, db_session
):
    """Selecting all of a large Trash and deleting it permanently must queue."""
    from sqlalchemy import insert

    count = 40_000
    now = datetime.utcnow()
    async with db_session() as session:
        first_id = (await session.scalar(select(text("max(id)")).select_from(Asset)) or 0) + 1
        await session.execute(
            insert(Asset),
            [
                {
                    "asset_type": "image",
                    "state": "trashed",
                    "created_at": now,
                    "updated_at": now,
                    "deleted_at": now,
                }
                for _ in range(count)
            ],
        )
        await session.commit()
        asset_ids = list(
            await session.scalars(
                select(Asset.id).where(Asset.id >= first_id, Asset.state == "trashed")
            )
        )
    assert len(asset_ids) == count

    with patch("delete_operations.ensure_delete_worker_started"):
        response = await client.post(
            "/api/assets/batch/permanent", json={"asset_ids": asset_ids}
        )
    assert response.status_code == 202, response.text
    assert response.json()["accepted"] == count
