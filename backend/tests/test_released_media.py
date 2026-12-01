"""Durable release, ownership races and evidence-limited repair."""

import json
import sqlite3
from datetime import datetime

import pytest
from sqlalchemy import delete, select

from asset_deletion_service import permanently_delete_asset, preview_asset_deletion
from asset_service import (
    AssetServiceError,
    acquire_media_owner,
    create_asset_from_media,
    create_working_document,
    trash_asset,
)
from database import AssetRevision, DeleteOperationItem, Flow, MediaItem, MediaOwner
from flow_result_service import finalize_flow_media_result, release_flow_media_results
from implicit_markers import IMAGE_EDITOR_TOOL_ID
from repair_released_media import repair
from tests.helpers.generation import create_generation_job
from tests.helpers.media import create_media_item


@pytest.mark.asyncio
async def test_document_deletion_preview_matches_queue_and_late_writer(db_session):
    async with db_session() as session:
        primary = await create_media_item(session)
        asset = await create_asset_from_media(session, media_id=primary.id)
        doc = await create_working_document(
            session, asset_id=asset.id, editor_type="test"
        )
        candidate = await create_media_item(session)
        shared = await create_media_item(session)
        for media in (candidate, shared):
            await acquire_media_owner(
                session,
                media_id=media.id,
                root_kind="working_document",
                root_id=doc.id,
                role="result",
            )
        await create_asset_from_media(session, media_id=shared.id)
        await trash_asset(session, asset_id=asset.id)
        await session.commit()
        preview = await preview_asset_deletion(session, asset_id=asset.id)
        assert set(preview.collectible_media_ids) == {primary.id, candidate.id}
        assert preview.retained_media_ids == [shared.id]
        async with db_session() as stale:
            cached = await stale.get(MediaItem, candidate.id)
            result = await permanently_delete_asset(
                session, asset_id=asset.id, profile_id="default"
            )
            queued = set(
                await session.scalars(
                    select(DeleteOperationItem.media_id).where(
                        DeleteOperationItem.operation_id == result.operation.id
                    )
                )
            )
            assert queued == set(preview.collectible_media_ids)
            assert result.retained_media_ids == preview.retained_media_ids
            assert cached.deletion_pending_at is None
            with pytest.raises(AssetServiceError, match="unavailable"):
                await acquire_media_owner(
                    stale,
                    media_id=cached.id,
                    root_kind="upload",
                    root_id="late",
                    role="result",
                )
            with pytest.raises(AssetServiceError, match="document is unavailable"):
                await acquire_media_owner(
                    stale,
                    media_id=shared.id,
                    root_kind="working_document",
                    root_id=doc.id,
                    role="result",
                )


@pytest.mark.asyncio
async def test_flow_trash_preserves_results_and_permanent_delete_protects_fork(
    client, db_session
):
    fid = (await client.post("/api/flows", json={"name": "parent"})).json()["id"]
    async with db_session() as session:
        media = await create_media_item(session)
        await finalize_flow_media_result(
            session,
            flow_id=fid,
            equation_key="r/test",
            media_ids=[media.id],
            disposition="internal",
        )
        await session.commit()
    from flow_runtime.paths import get_flow_state_db_path

    with sqlite3.connect(get_flow_state_db_path(fid)) as db:
        db.execute(
            "INSERT INTO equations (equation_key,equation_type,status,created_at,result_media_ids) "
            "VALUES ('r/test','tool','completed','2025-01-01',?)",
            (json.dumps([media.id]),),
        )
    child = (await client.post(f"/api/flows/{fid}/fork", json={})).json()["id"]
    async with db_session() as session:
        assert await session.scalar(
            select(MediaOwner.id).where(
                MediaOwner.root_id == f"{child}:r/test", MediaOwner.deleted_at.is_(None)
            )
        )
        # Simulate a fork created before inherited contextual ownership was recorded.
        await session.execute(delete(MediaOwner).where(MediaOwner.root_id == f"{child}:r/test"))
        await session.commit()
    grandchild = (await client.post(f"/api/flows/{child}/fork", json={})).json()["id"]
    async with db_session() as session:
        assert await session.scalar(select(MediaOwner.id).where(
            MediaOwner.root_id == f"{grandchild}:r/test", MediaOwner.deleted_at.is_(None)
        ))
    leaf = (await client.post(f"/api/flows/{grandchild}/fork", json={})).json()["id"]
    # The intermediate fork no longer publishes the result, but its older
    # copy still does. Neither has a contextual edge in a pre-upgrade chain.
    with sqlite3.connect(get_flow_state_db_path(grandchild)) as db:
        db.execute("UPDATE equations SET result_media_ids='[]' WHERE equation_key='r/test'")
    async with db_session() as session:
        await session.execute(delete(MediaOwner).where(
            MediaOwner.root_id.in_([f"{grandchild}:r/test", f"{leaf}:r/test"])
        ))
        await session.commit()
    assert (await client.delete(f"/api/flows/{child}?permanent=true")).status_code == 200
    assert (await client.delete(f"/api/flows/{fid}")).status_code == 200
    async with db_session() as session:
        assert (await session.get(MediaItem, media.id)).deletion_pending_at is None
    assert (await client.delete(f"/api/flows/{fid}?permanent=true")).status_code == 200
    async with db_session() as session:
        assert (await session.get(MediaItem, media.id)).deletion_pending_at is None
        assert await release_flow_media_results(session, flow_id=leaf) == [media.id]
        assert (await session.get(MediaItem, media.id)).deletion_pending_at is not None
        assert await release_flow_media_results(session, flow_id=leaf) == []


@pytest.mark.asyncio
async def test_repair_requires_positive_evidence_and_is_repeatable(
    db_session, tmp_path
):
    async with db_session() as session:
        old_flow, current, old_doc, old_rev, unrelated = [
            await create_media_item(session) for _ in range(5)
        ]
        flow = Flow(name="trashed", deleted_at=datetime.utcnow())
        session.add(flow)
        await session.flush()
        for key, mid in (("changed", old_flow.id), ("current", current.id)):
            session.add(
                MediaOwner(
                    root_kind="flow_equation",
                    root_id=f"{flow.id}:{key}",
                    media_id=mid,
                    role="result",
                    deleted_at=datetime.utcnow(),
                )
            )
        path = tmp_path / str(flow.id)
        path.mkdir()
        with sqlite3.connect(path / "state.db") as db:
            db.execute("CREATE TABLE tasks(payload,resolution)")
            db.execute("CREATE TABLE hitl_results(resolution)")
            db.execute(
                "CREATE TABLE equations(equation_key,result_media_ids,result,definition)"
            )
            db.executemany(
                "INSERT INTO equations(equation_key,result_media_ids) VALUES (?, ?)",
                [(key, json.dumps([current.id])) for key in ("changed", "current")],
            )
        job = await create_generation_job(
            session,
            status="completed",
            result_media_id=old_doc.id,
            output_disposition="context",
        )
        job.output_context_kind = "working_document"
        job.output_context_id = "98765"
        legacy = await create_media_item(session, file_path=tmp_path / "legacy.png")
        legacy.has_editor_sidecar = True
        (tmp_path / "legacy.png.stimmaedit.json").write_text(
            json.dumps({"source_media_id": unrelated.id})
        )
        job.result_media_ids = json.dumps([old_doc.id, current.id, unrelated.id])
        asset = await create_asset_from_media(session, media_id=current.id)
        revision = await session.get(AssetRevision, asset.current_revision_id)
        old_rev.tool_id = IMAGE_EDITOR_TOOL_ID
        session.add(
            MediaOwner(
                root_kind="asset_revision",
                root_id=str(revision.id),
                media_id=old_rev.id,
                idempotency_key=f"editor-output:{old_rev.id}:revision",
                role="primary",
                deleted_at=datetime.utcnow(),
            )
        )
        await session.commit()
        expected = {
            "missing_editor_document": [old_doc.id],
            "former_editor_revision": [old_rev.id],
            "replaced_flow_result": [old_flow.id],
        }
        unrelated_id = unrelated.id
        sidecar = tmp_path / "legacy.png.stimmaedit.json"
        sidecar.write_text(json.dumps({"source_media_id": [unrelated.id]}))
        assert not any((await repair(session, tmp_path, apply=False)).values())
        assert not any((await repair(session, tmp_path, apply=True)).values())
        sidecar.write_text(json.dumps({"source_media_id": unrelated_id}))
        assert await repair(session, tmp_path, apply=False) == expected
        assert await repair(session, tmp_path, apply=True) == expected
        assert not any((await repair(session, tmp_path, apply=True)).values())


@pytest.mark.asyncio
async def test_worker_collects_displaced_payload_but_preserves_shared_object(
    db_session, tmp_path
):
    import hashlib
    from delete_operations import _process_profile
    from storage_service import object_path, stage_managed_media

    payload = b"shared object"
    digest = hashlib.sha256(payload).hexdigest()
    async with db_session() as session:
        session.add(Flow(id=998, name="shared"))
        items = []
        for name in ("old.png", "new.png"):
            source = tmp_path / name
            source.write_bytes(payload)
            media = await create_media_item(
                session, file_path=source, file_hash=digest, file_size=len(payload)
            )
            obj = await stage_managed_media(session, media=media, profile_id="default")
            items.append(media.id)
            await finalize_flow_media_result(
                session,
                flow_id=998,
                equation_key="r/shared",
                media_ids=[media.id],
                disposition="internal",
            )
        stored = object_path("default", obj.object_key)
        await session.commit()
    for _ in range(20):
        if not await _process_profile("default"):
            break
    async with db_session() as session:
        assert await session.get(MediaItem, items[0]) is None
        assert (await session.get(MediaItem, items[1])).deletion_pending_at is None
        assert stored.read_bytes() == payload
