"""Phase 2 local privacy & permanent-deletion hardening regression tests.

Covers:
- Item 10: Per-profile `deletion_epoch`, `Cache-Control: no-store`,
  `POST /api/db/{db_guid}/cache/check-live`, WS eviction payloads & connect metadata.
- Item 11: 5-minute closed ToolView tab retention (`workspace_docs` + `workspace_blobs/`).
- Item 12: Immediate `parameters` scrub on cancelled jobs, settled batch-failed scrub,
  and startup / TTL hard-deletion of failed & cancelled `GenerationJob` rows.
- Item 13: Fluent (`prompt_programs/`) in-memory bounded LRU with zero disk writes,
  leaving `config.yaml` Fluent settings untouched.
- Item 15: Complete permanent chat deletion including `chat_{id}_draft` docs & blobs,
  without redacting surviving chats when only a media item is deleted.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import delete, select
from starlette.testclient import TestClient

import workspace_service
from asset_service import create_asset_from_media
from chat_deletion_service import finalize_due_chat_deletions
from database import (
    Chat,
    ChatItem,
    DatabaseMeta,
    GenerationJob,
    ManagedArtifact,
    MediaItem,
    WorkspaceDoc,
)
from deletion_epoch import DELETION_EPOCH_META_KEY, get_deletion_epoch
from generation_queue import (
    CANCELLED_JOB_RETENTION,
    FAILED_JOB_RETENTION,
    get_generation_queue,
)
import bcrypt

from fastapi import FastAPI

from config import get_settings
from core.profile_context import get_current_profile
from database_registry import get_database_registry
from prompt_programs.narrow import NarrowCache
from prompt_programs.store import MemoryLRU, ProgramStore, program_key
from prompt_programs.variant_pools import VariantStore
from tests.helpers.media import create_media_item
from tests.helpers.ws import MockWebSocketManager
from tests.test_trash import wait_for_delete_operation


def _current_profile_and_db():
    settings = get_settings()
    profile_id = get_current_profile() or settings.profiles[0].id
    db = get_database_registry().get_database(profile_id)
    profile = settings.get_profile(profile_id)
    return profile_id, profile, db


def _write_png(path: Path, color: tuple[int, int, int] = (20, 40, 60)) -> str:
    img = Image.new("RGB", (32, 32), color=color)
    img.save(path, format="PNG")
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Item 10: deletion_epoch, check-live, WS payloads, Cache-Control: no-store
# ---------------------------------------------------------------------------


class TestItem10SurgicalMediaCache:
    @pytest.mark.asyncio
    async def test_deletion_epoch_profiles_and_check_live(
        self, client: AsyncClient, db_session, tmp_path: Path
    ):
        _, _, db = _current_profile_and_db()
        db_guid = db.db_guid

        # Bootstrap endpoints expose deletion_epoch
        profiles_res = await client.get("/api/profiles")
        assert profiles_res.status_code == 200
        current_res = await client.get("/api/profiles/current")
        assert current_res.status_code == 200
        initial_epoch = current_res.json()["deletion_epoch"]
        assert isinstance(initial_epoch, int)
        assert any(
            p["db_guid"] == db_guid and p["deletion_epoch"] == initial_epoch
            for p in profiles_res.json()["profiles"]
        )

        # Create 3 media items: active, trashed, and one to permanently delete
        active_path = tmp_path / "active.png"
        trashed_path = tmp_path / "trashed.png"
        victim_path = tmp_path / "victim.png"
        active_hash = _write_png(active_path, (10, 20, 30))
        trashed_hash = _write_png(trashed_path, (40, 50, 60))
        victim_hash = _write_png(victim_path, (70, 80, 90))

        async with db_session() as session:
            active = await create_media_item(
                session, file_path=str(active_path), file_hash=active_hash
            )
            trashed = await create_media_item(
                session,
                file_path=str(trashed_path),
                file_hash=trashed_hash,
            )
            victim = await create_media_item(
                session, file_path=str(victim_path), file_hash=victim_hash
            )
            await create_asset_from_media(session, media_id=active.id)
            await create_asset_from_media(session, media_id=trashed.id)
            trashed.deleted_at = datetime.utcnow()
            victim_asset = await create_asset_from_media(session, media_id=victim.id)
            victim_asset_id = victim_asset.id
            await session.commit()

        # Media & thumbnail routes return Cache-Control: no-store
        thumb_res = await client.get(f"/api/db/{db_guid}/thumbnail/{active_hash}?size=128")
        assert thumb_res.status_code == 200
        assert thumb_res.headers.get("cache-control") == "no-store"

        file_res = await client.get(f"/api/db/{db_guid}/media/by-hash/{active_hash}/file")
        assert file_res.status_code == 200
        assert file_res.headers.get("cache-control") == "no-store"

        # Trash then permanently delete victim asset and inspect WS broadcasts
        trash_res = await client.delete(f"/api/assets/{victim_asset_id}")
        assert trash_res.status_code == 200

        mock_ws = MockWebSocketManager()
        with patch("delete_operations.ws_manager", mock_ws):
            del_res = await client.delete(f"/api/assets/{victim_asset_id}/permanent")
            assert del_res.status_code == 202
            op_id = del_res.json()["operation"]["id"]
            completed = await wait_for_delete_operation(client, op_id)
        assert completed["status"] == "completed"

        # Epoch incremented monotonically and NO deleted hash is stored in _meta
        async with db_session() as session:
            new_epoch = await get_deletion_epoch(session)
            assert new_epoch > initial_epoch
            meta_rows = list(await session.scalars(select(DatabaseMeta)))
            assert all(victim_hash not in (row.value or "") for row in meta_rows)
            assert any(row.key == DELETION_EPOCH_META_KEY for row in meta_rows)

        # Permanent-delete WS payload carries file_hashes + deletion_epoch + db_guid
        delete_events = (
            mock_ws.get_broadcasts("asset_permanently_deleted")
            + mock_ws.get_broadcasts("media_permanently_deleted")
        )
        assert delete_events, "Expected permanent deletion WS broadcast"
        assert any(
            victim_hash in (payload.get("file_hashes") or [])
            and payload.get("file_hash") == victim_hash
            and payload.get("db_guid") == db_guid
            and isinstance(payload.get("deletion_epoch"), int)
            and payload["deletion_epoch"] > initial_epoch
            for _, payload in delete_events
        )

        # check-live keeps active AND trashed live, excludes permanently deleted & unknown
        check_res = await client.post(
            f"/api/db/{db_guid}/cache/check-live",
            json={"hashes": [active_hash, trashed_hash, victim_hash, "nonexistent_hash"]},
        )
        assert check_res.status_code == 200
        assert check_res.headers.get("cache-control") == "no-store"
        body = check_res.json()
        assert set(body["live"]) == {active_hash, trashed_hash}
        assert body["deletion_epoch"] == new_epoch

        # Profiles bootstrap reflects updated deletion_epoch
        current_after = await client.get("/api/profiles/current")
        assert current_after.json()["deletion_epoch"] == new_epoch

    @pytest.mark.asyncio
    async def test_check_live_excludes_deletion_pending_and_enforces_pin(
        self, client: AsyncClient, db_session, tmp_path: Path
    ):
        _, profile, db = _current_profile_and_db()
        db_guid = db.db_guid
        pending_path = tmp_path / "pending.png"
        pending_hash = _write_png(pending_path, (90, 10, 10))

        async with db_session() as session:
            pending_item = await create_media_item(
                session,
                file_path=str(pending_path),
                file_hash=pending_hash,
            )
            pending_item.deletion_pending_at = datetime.utcnow()
            await session.commit()

        # deletion_pending_at items are excluded from live
        res = await client.post(
            f"/api/db/{db_guid}/cache/check-live",
            json={"hashes": [pending_hash]},
        )
        assert res.status_code == 200
        assert res.json()["live"] == []

        # Batch limit (>5000 hashes) rejected with 400
        too_many = await client.post(
            f"/api/db/{db_guid}/cache/check-live",
            json={"hashes": [f"h{i}" for i in range(5001)]},
        )
        assert too_many.status_code == 400

        # PIN protection enforced on check-live
        old_pin_hash = profile.pin_hash
        try:
            profile.pin_hash = bcrypt.hashpw(b"2468", bcrypt.gensalt()).decode("utf-8")
            denied = await client.post(
                f"/api/db/{db_guid}/cache/check-live",
                json={"hashes": [pending_hash]},
            )
            assert denied.status_code == 403

            allowed = await client.post(
                f"/api/db/{db_guid}/cache/check-live",
                json={"hashes": [pending_hash]},
                headers={"X-Profile-PIN": "2468"},
            )
            assert allowed.status_code == 200
        finally:
            profile.pin_hash = old_pin_hash

    def test_websocket_connected_exposes_deletion_epoch_and_db_guid(
        self, db_session, monkeypatch
    ):
        import routes.realtime as realtime
        from utils.websocket import WebSocketManager

        profile_id, _, db = _current_profile_and_db()
        monkeypatch.setattr(realtime, "ws_manager", WebSocketManager())
        ws_app = FastAPI()
        ws_app.include_router(realtime.router)
        with TestClient(ws_app) as tc:
            with tc.websocket_connect(f"/ws?realtime=1&profile={profile_id}") as ws:
                welcome = ws.receive_json()
                assert welcome["event"] == "connected"
                data = welcome["data"]
                assert data["db_guid"] == db.db_guid
                assert isinstance(data["deletion_epoch"], int)
                assert data["deletion_epoch"] >= 0

                ws.send_json(
                    {
                        "event": "realtime_scope",
                        "data": {"profile_id": profile_id, "seq": 1},
                    }
                )
                applied = ws.receive_json()
                assert applied["event"] == "realtime_scope_applied"
                assert applied["data"]["db_guid"] == db.db_guid
                assert applied["data"]["deletion_epoch"] == data["deletion_epoch"]


# ---------------------------------------------------------------------------
# Item 11: 5-minute closed ToolView tab retention
# ---------------------------------------------------------------------------


class TestItem11WorkspaceRetention:
    @pytest.mark.asyncio
    async def test_closed_tab_and_blob_purged_after_5_minutes(self, db_session):
        assert workspace_service.RETENTION == timedelta(minutes=5)

        profile_id, _, _ = _current_profile_and_db()
        blob_bytes = b"sensitive-tool-mask-bytes"
        open_blob_bytes = b"still-open-tool-blob-bytes"
        closed_digest = hashlib.sha256(blob_bytes).hexdigest()
        open_digest = hashlib.sha256(open_blob_bytes).hexdigest()
        closed_blob_path = workspace_service.blob_dir(profile_id) / closed_digest
        open_blob_path = workspace_service.blob_dir(profile_id) / open_digest

        now = datetime.utcnow()
        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            await workspace_service.put_blob(session, "tool_closed_mask", blob_bytes)
            await workspace_service.put_blob(session, "tool_open_mask", open_blob_bytes)
            closed_blob_doc = await session.get(WorkspaceDoc, ("blob", "tool_closed_mask"))
            assert closed_blob_doc is not None
            closed_blob_doc.deleted_at = now - timedelta(minutes=4)
            session.add(
                WorkspaceDoc(
                    namespace="kv",
                    key="tool_closed_state",
                    value='{"prompt":"secret closed prompt"}',
                    deleted_at=now - timedelta(minutes=4),
                )
            )
            await session.commit()
            assert closed_blob_path.exists()
            assert open_blob_path.exists()

            # At 4 minutes (< 5 min RETENTION), nothing is purged yet.
            purged_early = await workspace_service.purge_expired(session, profile_id, now=now)
            assert purged_early["docs"] == 0
            assert closed_blob_path.exists()

            # At 6 minutes (> 5 min RETENTION), closed docs and orphaned blob are purged.
            purged_due = await workspace_service.purge_expired(
                session, profile_id, now=now + timedelta(minutes=2)
            )
            assert purged_due["docs"] == 2
            assert purged_due["files"] >= 1
            remaining = {
                (doc.namespace, doc.key)
                for doc in (await session.scalars(select(WorkspaceDoc)))
            }
            assert remaining == {("blob", "tool_open_mask")}
            assert not closed_blob_path.exists()
            assert open_blob_path.exists()

        # Cleanup open blob test file
        open_blob_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Item 12: Failed & cancelled GenerationJob scrub and hard-deletion
# ---------------------------------------------------------------------------


class TestItem12GenerationJobCleanup:
    @pytest.mark.asyncio
    async def test_cancel_scrubs_parameters_and_purge_deletes_terminal_rows(self, db_session):
        assert FAILED_JOB_RETENTION == timedelta(hours=1)
        assert CANCELLED_JOB_RETENTION == timedelta(minutes=5)

        now = datetime.utcnow()
        secret_params = json.dumps({"prompt": "super secret cancelled prompt", "seed": 42})

        def _make_job(**kwargs):
            return GenerationJob(
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                folder_path="/tmp/test-gen",
                **kwargs,
            )

        async with db_session() as session:
            standalone_cancel = _make_job(
                status="queued",
                parameters=secret_params,
                created_at=now,
            )
            batch_first = _make_job(
                status="queued",
                batch_id="batch-active-1",
                batch_total=2,
                parameters=json.dumps(
                    {
                        "prompt": "secret batch prompt",
                        "_batch_presentation_only": True,
                    }
                ),
                created_at=now,
            )
            old_failed = _make_job(
                status="failed",
                parameters=json.dumps({"prompt": "old failed prompt"}),
                error="boom",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            fresh_failed = _make_job(
                status="failed",
                parameters=json.dumps({"prompt": "fresh failed prompt"}),
                error="recent boom",
                created_at=now - timedelta(minutes=10),
                completed_at=now - timedelta(minutes=10),
            )
            settled_batch_failed = _make_job(
                status="failed",
                batch_id="batch-settled-1",
                parameters=json.dumps({"prompt": "settled batch secret"}),
                error="boom",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            settled_batch_ok = _make_job(
                status="completed",
                batch_id="batch-settled-1",
                parameters=json.dumps({"prompt": "keep completed"}),
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            session.add_all(
                [
                    standalone_cancel,
                    batch_first,
                    old_failed,
                    fresh_failed,
                    settled_batch_failed,
                    settled_batch_ok,
                ]
            )
            await session.commit()
            standalone_id = standalone_cancel.id
            batch_first_id = batch_first.id
            old_failed_id = old_failed.id
            fresh_failed_id = fresh_failed.id
            settled_batch_failed_id = settled_batch_failed.id
            settled_batch_ok_id = settled_batch_ok.id

        # 1. Immediate parameter scrub on cancel_job
        generation_queue = get_generation_queue()
        assert await generation_queue.cancel_job(standalone_id) is True
        assert await generation_queue.cancel_job(batch_first_id) is True

        async with db_session() as session:
            c1 = await session.get(GenerationJob, standalone_id)
            assert c1 is not None
            assert c1.status == "cancelled"
            assert json.loads(c1.parameters) == {"_scrubbed": True}
            assert c1.to_dict()["inputs_scrubbed"] is True

            cb = await session.get(GenerationJob, batch_first_id)
            assert cb is not None
            assert cb.status == "cancelled"
            cb_params = json.loads(cb.parameters)
            assert "prompt" not in cb_params
            assert cb_params.get("_scrubbed") is True
            assert cb_params.get("_batch_presentation_only") is True
            assert cb.to_dict()["inputs_scrubbed"] is True

        # 2. Periodic purge (1h failed / 5m cancelled): deletes old_failed, scrubs settled_batch_failed,
        # keeps fresh_failed and settled_batch_ok.
        stats = await generation_queue.purge_failed_and_cancelled_jobs(now=now)
        assert stats["deleted_failed"] >= 1
        assert stats["scrubbed_batch"] >= 1

        async with db_session() as session:
            assert await session.get(GenerationJob, old_failed_id) is None
            assert await session.get(GenerationJob, fresh_failed_id) is not None
            sb_fail = await session.get(GenerationJob, settled_batch_failed_id)
            assert sb_fail is not None
            assert json.loads(sb_fail.parameters) == {"_scrubbed": True}
            assert sb_fail.to_dict()["inputs_scrubbed"] is True
            assert await session.get(GenerationJob, settled_batch_ok_id) is not None

        # 3. Startup purge (TTL=0): deletes fresh_failed and standalone_cancel immediately.
        await generation_queue.purge_failed_and_cancelled_jobs(
            failed_ttl=timedelta(0),
            cancelled_ttl=timedelta(0),
            now=now + timedelta(seconds=1),
        )
        async with db_session() as session:
            assert await session.get(GenerationJob, fresh_failed_id) is None
            assert await session.get(GenerationJob, standalone_id) is None
            assert await session.get(GenerationJob, settled_batch_ok_id) is not None


# ---------------------------------------------------------------------------
# Item 13: Fluent (prompt_programs/) in-memory bounded LRU, zero disk writes
# ---------------------------------------------------------------------------


class TestItem13FluentInMemoryLRU:
    def test_zero_disk_writes_and_bounded_lru_eviction(self, tmp_path: Path):
        root = tmp_path / "prompt_programs"
        assert not root.exists()

        # ProgramStore writes nothing to disk
        pstore = ProgramStore(root)
        pkey = program_key({"prompt": "a quiet cabin in the woods"})
        pstore.put(pkey, {"version": 2, "prompt": "a quiet cabin in the woods", "slots": []})
        got_prog = pstore.get(pkey)
        assert got_prog is not None
        assert got_prog["prompt"] == "a quiet cabin in the woods"

        # NarrowCache writes nothing to disk
        ncache = NarrowCache(root)
        ncache.put("narrow-key-1", ["calm", "misty"])
        assert ncache.get("narrow-key-1") == ["calm", "misty"]
        ncache.put_raw("narrow-raw-1", {"kind": "mood", "options": ["calm", "misty"]})
        assert ncache.get_raw("narrow-raw-1") == {"kind": "mood", "options": ["calm", "misty"]}

        # VariantStore writes nothing to disk across all caches (batches, session, removed, uses, seeds, judge)
        vstore = VariantStore(root)
        pool_key = program_key({"pool": "pool-1"})
        vstore.append(
            pool_key,
            {
                "batch": 1,
                "variants": [
                    {"text": "warm lantern light", "seeds": {}},
                    {"text": "soft fog", "seeds": {}},
                ],
            },
        )
        assert len(vstore.batches(pool_key)) == 1
        assert len(vstore.variants(pool_key)) == 2
        vstore.save_session(pool_key, {"messages": [{"role": "user", "content": "secret"}]})
        assert vstore.session(pool_key) == {"messages": [{"role": "user", "content": "secret"}]}
        vstore.remove(pool_key, ["warm lantern light"])
        assert "warm lantern light" in vstore.removed(pool_key)
        vstore.mark_used(pool_key, ["soft fog"])
        assert vstore.uses(pool_key).get("soft fog") == 1
        vstore.remember(pool_key, 42, {"slot": "oak"})
        assert vstore.seeded(pool_key, 42) == {"slot": "oak"}
        vstore.save_judge_scores(pool_key, {"soft fog": (0.1, 0.2)})
        assert "soft fog" in vstore.judge_scores(pool_key)

        # Zero files or directories created on disk!
        assert not root.exists()

        # Bounded MemoryLRU evicts oldest entry
        lru: MemoryLRU[int] = MemoryLRU(max_entries=2)
        lru.put("a", 1)
        lru.put("b", 2)
        assert lru.get("a") == 1  # touches "a", making "b" LRU
        lru.put("c", 3)
        assert lru.get("b") is None
        assert lru.get("a") == 1
        assert lru.get("c") == 3

        # config.yaml Fluent user settings remain unaffected by in-memory cache switch
        settings = get_settings()
        assert hasattr(settings.fluent, "people_from")
        assert hasattr(settings.fluent, "fix_model")


# ---------------------------------------------------------------------------
# Item 15: Complete permanent chat deletion (workspace_docs drafts + blobs)
# ---------------------------------------------------------------------------


class TestItem15ChatDraftDeletion:
    @pytest.mark.asyncio
    async def test_permanent_chat_delete_purges_draft_docs_and_orphan_blobs(self, db_session):
        profile_id, _, _ = _current_profile_and_db()
        orphan_bytes = b"orphan-chat-draft-attachment"
        shared_bytes = b"shared-chat-draft-attachment"
        orphan_digest = hashlib.sha256(orphan_bytes).hexdigest()
        shared_digest = hashlib.sha256(shared_bytes).hexdigest()
        orphan_path = workspace_service.blob_dir(profile_id) / orphan_digest
        shared_path = workspace_service.blob_dir(profile_id) / shared_digest

        now = datetime.utcnow()
        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            chat = Chat(name="Draft Chat")
            survivor_chat = Chat(name="Survivor Chat")
            session.add_all([chat, survivor_chat])
            await session.flush()
            chat_id = chat.id
            survivor_id = survivor_chat.id

            session.add(
                WorkspaceDoc(
                    namespace="kv",
                    key=f"chat_{chat_id}_draft",
                    value=json.dumps({"text": "unsent private draft"}),
                )
            )
            await workspace_service.put_blob(session, f"chat_{chat_id}_draft_img_0", orphan_bytes)
            await workspace_service.put_blob(session, f"chat_{chat_id}_draft_shared", shared_bytes)
            await workspace_service.put_blob(
                session, f"chat_{survivor_id}_draft_shared", shared_bytes
            )
            chat.deleted_at = now - timedelta(seconds=10)
            await session.commit()
            assert orphan_path.exists()
            assert shared_path.exists()

            result = await finalize_due_chat_deletions(
                session,
                profile_id=profile_id,
                now=now,
                grace_seconds=5,
            )
            assert result.finalized_chats == 1

            # Chat draft docs are deleted; survivor draft doc remains intact
            remaining_keys = {
                (d.namespace, d.key) for d in (await session.scalars(select(WorkspaceDoc)))
            }
            assert remaining_keys == {("blob", f"chat_{survivor_id}_draft_shared")}

            # Orphaned draft blob is staged as ManagedArtifact for deletion,
            # while shared blob is NOT staged for deletion.
            staged_paths = {
                a.locator
                for a in (
                    await session.scalars(
                        select(ManagedArtifact).where(
                            ManagedArtifact.artifact_kind == "workspace_blob",
                            ManagedArtifact.owner_kind == "delete_operation",
                        )
                    )
                )
            }
            assert str(orphan_path) in staged_paths
            assert str(shared_path) not in staged_paths

        # Cleanup test blob files
        orphan_path.unlink(missing_ok=True)
        shared_path.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_media_permanent_delete_does_not_redact_surviving_chat(
        self, client: AsyncClient, db_session, tmp_path: Path
    ):
        media_path = tmp_path / "chat-media.png"
        media_hash = _write_png(media_path, (15, 25, 35))

        async with db_session() as session:
            chat = Chat(name="Keep Transcript")
            session.add(chat)
            await session.flush()
            msg = ChatItem(
                chat_id=chat.id,
                item_type="user_message",
                message_text="Keep this surviving chat message verbatim",
            )
            session.add(msg)
            media = await create_media_item(
                session, file_path=str(media_path), file_hash=media_hash
            )
            asset = await create_asset_from_media(session, media_id=media.id)
            msg_id = msg.id
            asset_id = asset.id
            await session.commit()

        assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 200
        del_res = await client.delete(f"/api/assets/{asset_id}/permanent")
        assert del_res.status_code == 202
        completed = await wait_for_delete_operation(client, del_res.json()["operation"]["id"])
        assert completed["status"] == "completed"

        # Surviving chat transcript is untouched
        async with db_session() as session:
            surviving = await session.get(ChatItem, msg_id)
            assert surviving is not None
            assert surviving.message_text == "Keep this surviving chat message verbatim"


# ---------------------------------------------------------------------------
# Hardening regression tests (Sol review round 1: S1, S2, S7, S8, S9, S10, S11, S12)
# ---------------------------------------------------------------------------


class TestPhase2ReviewHardening:
    @pytest.mark.asyncio
    async def test_s2_current_profile_gates_deletion_epoch_on_pin(self, client: AsyncClient):
        profile_id, _, _ = _current_profile_and_db()
        settings = get_settings()
        profile_cfg = settings.get_profile(profile_id)
        assert profile_cfg is not None
        original_pin = profile_cfg.pin_hash
        try:
            profile_cfg.pin_hash = bcrypt.hashpw(b"1234", bcrypt.gensalt()).decode("utf-8")
            unauth = await client.get("/api/profiles/current", headers={"X-Profile-ID": profile_id})
            assert unauth.status_code == 200
            assert "deletion_epoch" not in unauth.json()

            wrong = await client.get(
                "/api/profiles/current",
                headers={"X-Profile-ID": profile_id, "X-Profile-PIN": "0000"},
            )
            assert wrong.status_code == 200
            assert "deletion_epoch" not in wrong.json()

            authed = await client.get(
                "/api/profiles/current",
                headers={"X-Profile-ID": profile_id, "X-Profile-PIN": "1234"},
            )
            assert authed.status_code == 200
            assert isinstance(authed.json().get("deletion_epoch"), int)
        finally:
            profile_cfg.pin_hash = original_pin

    @pytest.mark.asyncio
    async def test_s7_generation_reference_media_has_no_store_cache_control(
        self, client: AsyncClient
    ):
        from storage_service import managed_object_root

        profile_id, _, _ = _current_profile_and_db()
        refs_dir = managed_object_root(profile_id) / "generation_refs_test"
        refs_dir.mkdir(parents=True, exist_ok=True)
        ref_file = refs_dir / "ref_no_store_test.png"
        _write_png(ref_file, (90, 80, 70))
        try:
            res = await client.get(
                "/api/generate/reference-file",
                params={"path": str(ref_file)},
                headers={"X-Profile-ID": profile_id},
            )
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
        finally:
            ref_file.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_s8_staged_workspace_blob_rechecked_under_lock_before_unlink(self, db_session):
        import delete_operations

        profile_id, _, db = _current_profile_and_db()
        blob_bytes = b"reacquired-shared-blob-bytes"
        digest = hashlib.sha256(blob_bytes).hexdigest()
        blob_path = workspace_service.blob_dir(profile_id) / digest

        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            await workspace_service.put_blob(session, "other_live_doc", blob_bytes)
            await session.commit()

        assert blob_path.exists()
        try:
            fake_artifact = ManagedArtifact(
                artifact_kind="workspace_blob",
                owner_kind="delete_operation",
                owner_id=1,
                locator=str(blob_path),
            )
            await delete_operations._unlink_workspace_blob_artifacts(
                db, profile_id=profile_id, artifacts=[fake_artifact]
            )
            # Because `other_live_doc` still references this digest, the file MUST survive.
            assert blob_path.exists()
        finally:
            blob_path.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_s9_delayed_draft_writes_for_deleted_chat_are_dropped_or_rejected(
        self, db_session
    ):
        profile_id, _, _ = _current_profile_and_db()
        blob_bytes = b"zombie-draft-blob"
        digest = hashlib.sha256(blob_bytes).hexdigest()
        blob_path = workspace_service.blob_dir(profile_id) / digest
        blob_path.unlink(missing_ok=True)

        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            # Non-existent / permanently deleted chat id 999888
            changes = await workspace_service.apply_ops(
                session,
                [
                    {"namespace": "kv", "key": "chat_999888_draft", "value": {"text": "zombie"}},
                    {"namespace": "kv", "key": "valid_setting", "value": {"theme": "dark"}},
                ],
            )
            await session.commit()

            # Valid sibling op applied; zombie chat draft silently skipped.
            assert [c["key"] for c in changes] == ["valid_setting"]
            assert await workspace_service.get_doc(session, "kv", "chat_999888_draft") is None
            assert await workspace_service.get_doc(session, "kv", "valid_setting") is not None

            # Blob upload for deleted chat is rejected with 410 and writes no file to disk.
            with pytest.raises(workspace_service.WorkspaceError) as exc_info:
                await workspace_service.put_blob(session, "chat_999888_draft_img", blob_bytes)
            assert exc_info.value.status == 410
            assert not blob_path.exists()

    @pytest.mark.asyncio
    async def test_s10_s11_partial_batch_not_prematurely_scrubbed_and_interval_bounded(
        self, db_session
    ):
        from generation_queue import TERMINAL_JOB_CLEANUP_INTERVAL_SECONDS

        assert TERMINAL_JOB_CLEANUP_INTERVAL_SECONDS <= 60

        now = datetime.utcnow()
        async with db_session() as session:
            partial_failed = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-partial-s10",
                batch_total=3,
                parameters=json.dumps(
                    {"prompt": "keep until batch settles", "_batch_presentation_only": True}
                ),
                error="boom",
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            settled_failed = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-settled-s10",
                batch_total=2,
                parameters=json.dumps(
                    {
                        "prompt": "secret prompt to scrub",
                        "_batch_presentation_only": True,
                        "_batch_output_title": "Deck",
                    }
                ),
                error="boom",
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            settled_done = GenerationJob(
                status="completed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-settled-s10",
                batch_total=2,
                parameters=json.dumps({"prompt": "winner"}),
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            session.add_all([partial_failed, settled_failed, settled_done])
            await session.commit()
            partial_id = partial_failed.id
            settled_id = settled_failed.id

        generation_queue = get_generation_queue()
        await generation_queue.purge_failed_and_cancelled_jobs(now=now)

        async with db_session() as session:
            # Partial batch (only 1 of 3 jobs exists) was NOT scrubbed yet.
            p_row = await session.get(GenerationJob, partial_id)
            assert p_row is not None
            assert json.loads(p_row.parameters)["prompt"] == "keep until batch settles"

            # Settled batch (2 of 2 terminal) WAS scrubbed while preserving bookkeeping keys.
            s_row = await session.get(GenerationJob, settled_id)
            assert s_row is not None
            s_params = json.loads(s_row.parameters)
            assert "prompt" not in s_params
            assert s_params.get("_batch_presentation_only") is True
            assert s_params.get("_batch_output_title") == "Deck"

    def test_s12_variant_pool_root_caches_are_bounded(self, tmp_path: Path):
        import app_dirs
        from prompt_programs import variant_pools

        saved_stores = variant_pools._stores.copy()
        saved_writers = variant_pools._writers.copy()
        variant_pools._stores.clear()
        variant_pools._writers.clear()
        try:
            with patch.object(app_dirs, "get_profile_dir", side_effect=lambda pid: tmp_path / str(pid)):
                for i in range(variant_pools.MAX_ROOT_CACHES + 5):
                    variant_pools.writer_for(f"s12-profile-{i}")
            assert len(variant_pools._stores) <= variant_pools.MAX_ROOT_CACHES
            assert len(variant_pools._writers) <= variant_pools.MAX_ROOT_CACHES
        finally:
            variant_pools._stores.clear()
            variant_pools._stores.update(saved_stores)
            variant_pools._writers.clear()
            variant_pools._writers.update(saved_writers)

    @pytest.mark.asyncio
    async def test_s13_pin_change_broadcasts_global_invalidation_to_unauthenticated_ws_clients(
        self, db_session, monkeypatch
    ):
        import routes.realtime as realtime
        from utils.websocket import WebSocketManager

        profile_id, profile_cfg, db = _current_profile_and_db()
        original_pin = profile_cfg.pin_hash
        ws_mgr = WebSocketManager()
        monkeypatch.setattr(realtime, "ws_manager", ws_mgr)

        ws_app = FastAPI()
        ws_app.include_router(realtime.router)
        try:
            with TestClient(ws_app) as tc:
                # Client A connects while the profile is open (no PIN).
                with tc.websocket_connect(f"/ws?realtime=1&profile={profile_id}") as ws_a:
                    welcome = ws_a.receive_json()
                    assert welcome["event"] == "connected"

                    # Enable PIN on the profile (simulating Client B enabling PIN).
                    profile_cfg.pin_hash = bcrypt.hashpw(b"9999", bcrypt.gensalt()).decode("utf-8")

                    # Exact payload emitted by routes/profiles.py:set_pin (no profile_id, include_profile=False).
                    await ws_mgr.broadcast(
                        "profiles_updated",
                        {"db_guid": db.db_guid, "has_pin": True},
                        include_profile=False,
                    )

                    revocation = ws_a.receive_json()
                    assert revocation["event"] == "profiles_updated"
                    assert revocation["data"] == {"db_guid": db.db_guid, "has_pin": True}
        finally:
            profile_cfg.pin_hash = original_pin

    @pytest.mark.asyncio
    async def test_s17_retry_refuses_scrubbed_jobs_with_409(self, client: AsyncClient, db_session):
        now = datetime.utcnow()
        async with db_session() as session:
            job = GenerationJob(
                status="queued",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                parameters=json.dumps({"prompt": "secret prompt", "input_image": "img.png"}),
                folder_path="/tmp/test-gen",
                created_at=now,
            )
            session.add(job)
            await session.commit()
            job_id = job.id

        generation_queue = get_generation_queue()
        assert await generation_queue.cancel_job(job_id) is True

        # Retry must fail with 409 Conflict because original inputs were scrubbed.
        retry_res = await client.post(f"/api/generate/jobs/{job_id}/retry")
        assert retry_res.status_code == 409
        assert "cleared" in retry_res.json().get("detail", "").lower()

        # Job remains cancelled (not requeued).
        async with db_session() as session:
            refreshed = await session.get(GenerationJob, job_id)
            assert refreshed is not None
            assert refreshed.status == "cancelled"
            assert refreshed.to_dict()["inputs_scrubbed"] is True

    @pytest.mark.asyncio
    async def test_s17_concurrent_scrub_blocks_retry_commit(self, db_session):
        from fastapi import HTTPException
        from routes.generation import retry_generation_job

        now = datetime.utcnow()
        async with db_session() as session:
            job = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                parameters=json.dumps({"prompt": "race secret prompt"}),
                error="boom",
                folder_path="/tmp/test-gen",
                created_at=now,
                completed_at=now,
            )
            session.add(job)
            await session.commit()
            job_id = job.id

        # Simulate a concurrent scrub committing between retry's SELECT and UPDATE.
        async with db_session() as retry_session:
            real_execute = retry_session.execute
            scrubbed_mid_flight = False

            async def racing_execute(stmt, *args, **kwargs):
                nonlocal scrubbed_mid_flight
                res = await real_execute(stmt, *args, **kwargs)
                if not scrubbed_mid_flight:
                    scrubbed_mid_flight = True
                    async with db_session() as other_session:
                        other_job = await other_session.get(GenerationJob, job_id)
                        assert other_job is not None
                        other_job.parameters = json.dumps({"_scrubbed": True})
                        await other_session.commit()
                return res

            retry_session.execute = racing_execute
            with pytest.raises(HTTPException) as exc_info:
                await retry_generation_job(job_id, session=retry_session)
            assert exc_info.value.status_code == 409

        # Scrubbed parameters MUST survive intact and job MUST NOT be requeued.
        async with db_session() as check_session:
            final_job = await check_session.get(GenerationJob, job_id)
            assert final_job is not None
            assert final_job.status == "failed"
            assert json.loads(final_job.parameters) == {"_scrubbed": True}

    @pytest.mark.asyncio
    async def test_s18_interrupted_batch_submission_closes_on_recovery_and_scrubs(self, db_session):
        now = datetime.utcnow()
        async with db_session() as session:
            interrupted_child = GenerationJob(
                status="processing",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-interrupted-s18",
                batch_total=3,
                parameters=json.dumps(
                    {
                        "prompt": "secret prompt from interrupted batch",
                        "_batch_presentation_only": True,
                    }
                ),
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(minutes=10),
            )
            session.add(interrupted_child)
            await session.commit()
            child_id = interrupted_child.id

        generation_queue = get_generation_queue()
        await generation_queue.cleanup_stale_jobs()
        await generation_queue.purge_failed_and_cancelled_jobs(
            failed_ttl=timedelta(0),
            cancelled_ttl=timedelta(0),
            now=now + timedelta(seconds=1),
        )

        async with db_session() as session:
            row = await session.get(GenerationJob, child_id)
            assert row is not None
            assert row.status == "failed"
            assert row.batch_total == 1
            params = json.loads(row.parameters)
            assert "prompt" not in params
            assert params.get("_scrubbed") is True
            assert params.get("_batch_presentation_only") is True

    @pytest.mark.asyncio
    async def test_s20_chat_draft_deletion_escapes_sql_like_wildcards(self, db_session):
        profile_id, _, _ = _current_profile_and_db()
        now = datetime.utcnow()
        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            chat = Chat(name="Wildcard Test Chat")
            session.add(chat)
            await session.flush()
            chat_id = chat.id
            chat.deleted_at = now - timedelta(seconds=10)

            session.add_all(
                [
                    WorkspaceDoc(namespace="kv", key=f"chat_{chat_id}_draft", value='{"a":1}'),
                    WorkspaceDoc(namespace="kv", key=f"chat_{chat_id}_draft_extra", value='{"a":2}'),
                    WorkspaceDoc(namespace="kv", key=f"chat_{chat_id}_drafts", value='{"keep":1}'),
                    WorkspaceDoc(namespace="kv", key=f"chatX{chat_id}XdraftXfoo", value='{"keep":2}'),
                    WorkspaceDoc(namespace="kv", key=f"CHAT_{chat_id}_DRAFT_BLOB", value='{"keep":3}'),
                ]
            )
            await session.commit()

            result = await finalize_due_chat_deletions(
                session, profile_id=profile_id, now=now, grace_seconds=5
            )
            assert result.finalized_chats == 1

            remaining_keys = {
                doc.key for doc in (await session.scalars(select(WorkspaceDoc)))
            }
            assert f"chat_{chat_id}_draft" not in remaining_keys
            assert f"chat_{chat_id}_draft_extra" not in remaining_keys
            assert f"chat_{chat_id}_drafts" in remaining_keys
            assert f"chatX{chat_id}XdraftXfoo" in remaining_keys
            assert f"CHAT_{chat_id}_DRAFT_BLOB" in remaining_keys

    @pytest.mark.asyncio
    async def test_s21_overflow_chat_id_draft_skipped_without_aborting_batch(self, db_session):
        async with db_session() as session:
            await session.execute(delete(WorkspaceDoc))
            changes = await workspace_service.apply_ops(
                session,
                [
                    {
                        "namespace": "kv",
                        "key": "chat_9223372036854775808_draft",
                        "value": {"text": "overflow"},
                    },
                    {
                        "namespace": "kv",
                        "key": "valid_sibling_s21",
                        "value": {"ok": True},
                    },
                ],
            )
            await session.commit()

            assert [c["key"] for c in changes] == ["valid_sibling_s21"]
            assert (
                await workspace_service.get_doc(session, "kv", "chat_9223372036854775808_draft")
                is None
            )
            assert await workspace_service.get_doc(session, "kv", "valid_sibling_s21") is not None

    def test_s22_held_and_active_pool_writer_survives_root_churn(self, tmp_path: Path):
        import app_dirs
        from prompt_programs import variant_pools

        saved_roots = variant_pools._VARIANT_ROOTS.copy()
        saved_stores = variant_pools._stores.copy()
        saved_writers = variant_pools._writers.copy()
        variant_pools._VARIANT_ROOTS.clear()
        variant_pools._stores.clear()
        variant_pools._writers.clear()
        try:
            with patch.object(
                app_dirs, "get_profile_dir", side_effect=lambda pid: tmp_path / str(pid)
            ):
                held_writer = variant_pools.writer_for("s22-held-profile")
                # Mark active work in flight on the writer so its root stays registered.
                held_writer._active_runs = 1

                for i in range(variant_pools.MAX_ROOT_CACHES + 10):
                    variant_pools.writer_for(f"s22-churn-{i}")

                # Active root was NOT evicted during churn.
                assert str(held_writer.store.root) in variant_pools._writers
                assert str(held_writer.store.root) in variant_pools._stores

                # Save a turn through the original writer; store_for reads the exact same turn.
                pool_key = program_key({"pool": "s22"})
                held_writer.store.save_session(pool_key, {"turn": 1, "text": "preserved"})
                replacement_store = variant_pools.store_for("s22-held-profile")
                assert replacement_store.session(pool_key) == {"turn": 1, "text": "preserved"}

                # Once active work drains, eviction keeps caches bounded, yet a still-referenced
                # writer shares live state if queried again.
                held_writer._active_runs = 0
                variant_pools._evict_idle_roots()
                assert len(variant_pools._stores) <= variant_pools.MAX_ROOT_CACHES
                assert len(variant_pools._writers) <= variant_pools.MAX_ROOT_CACHES
                held_writer.store.save_session(pool_key, {"turn": 2, "text": "still-shared"})
                assert variant_pools.store_for("s22-held-profile").session(pool_key) == {
                    "turn": 2,
                    "text": "still-shared",
                }

                # Round 3 S22 regression: when all retained roots are active (MAX_ROOT_CACHES=2),
                # acquiring a 3rd idle writer must NOT evict it before returning, and a second
                # lookup for the same root must return the exact same PoolWriter instance.
                variant_pools._VARIANT_ROOTS.clear()
                variant_pools._stores.clear()
                variant_pools._writers.clear()
                with patch.object(variant_pools, "MAX_ROOT_CACHES", 2):
                    wa = variant_pools.writer_for("s22-sat-a")
                    wb = variant_pools.writer_for("s22-sat-b")
                    wa._active_runs = 1
                    wb._active_runs = 1
                    wc1 = variant_pools.writer_for("s22-sat-c")
                    assert str(wc1.store.root) in variant_pools._writers
                    wc2 = variant_pools.writer_for("s22-sat-c")
                    assert wc2 is wc1
                    wa._active_runs = 0
                    wb._active_runs = 0
                    variant_pools._evict_idle_roots()
                    assert len(variant_pools._writers) <= 2
        finally:
            variant_pools._VARIANT_ROOTS.clear()
            variant_pools._VARIANT_ROOTS.update(saved_roots)
            variant_pools._stores.clear()
            variant_pools._stores.update(saved_stores)
            variant_pools._writers.clear()
            variant_pools._writers.update(saved_writers)

    @pytest.mark.asyncio
    async def test_s23_durable_media_marks_cacheable_and_transient_fallback_omits_it(
        self, client: AsyncClient, db_session, tmp_path: Path
    ):
        _, _, db = _current_profile_and_db()
        db_guid = db.db_guid
        img_path = tmp_path / "s23_test.png"
        img_hash = _write_png(img_path, (33, 44, 55))

        async with db_session() as session:
            item = await create_media_item(session, file_path=str(img_path), file_hash=img_hash)
            await create_asset_from_media(session, media_id=item.id)
            await session.commit()

        # Durable thumbnail includes explicit cache-eligibility header.
        thumb_res = await client.get(f"/api/db/{db_guid}/thumbnail/{img_hash}?size=128")
        assert thumb_res.status_code == 200
        assert thumb_res.headers.get("x-stimma-media-cacheable") == "1"
        assert thumb_res.headers.get("cache-control") == "no-store"

        # Transient variant fallback (when variant generation fails) returns 200 WITHOUT
        # X-Stimma-Media-Cacheable so caches never pin the full original under the variant URL.
        with (
            patch("utils.image_variants.variant_serves_original", return_value=False),
            patch(
                "routes.media_files._run_pooled_job",
                side_effect=RuntimeError("transient failure"),
            ),
        ):
            fallback_res = await client.get(
                f"/api/db/{db_guid}/media/by-hash/{img_hash}/variant/screen"
            )
        assert fallback_res.status_code == 200
        assert fallback_res.headers.get("cache-control") == "no-store"
        assert fallback_res.headers.get("x-stimma-media-cacheable") is None

    @pytest.mark.asyncio
    async def test_s25_reverse_retry_race_does_not_overwrite_queued_job(
        self, db_session, monkeypatch
    ):
        from routes.generation import retry_generation_job

        profile_id, _, db = _current_profile_and_db()
        now = datetime.utcnow()
        batch_id = "batch-s25-reverse-race"

        async with db_session() as session:
            retried_failed = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=3,
                parameters=json.dumps(
                    {"prompt": "keep me on retry", "seed": 111, "_batch_presentation_only": True}
                ),
                error="boom",
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(minutes=2),
                completed_at=now - timedelta(minutes=1),
            )
            unretried_failed = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=3,
                parameters=json.dumps(
                    {"prompt": "scrub me", "seed": 222, "_batch_presentation_only": True}
                ),
                error="boom2",
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(minutes=2),
                completed_at=now - timedelta(minutes=1),
            )
            finishing_job = GenerationJob(
                status="completed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=3,
                parameters=json.dumps(
                    {"prompt": "done", "seed": 333, "_batch_presentation_only": True}
                ),
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(minutes=2),
                completed_at=now,
            )
            session.add_all([retried_failed, unretried_failed, finishing_job])
            await session.commit()
            retried_id = retried_failed.id
            unretried_id = unretried_failed.id

        generation_queue = get_generation_queue()
        broadcasts: list[tuple[str, dict]] = []

        class _FakeWS:
            async def broadcast(self, event: str, data: dict, **_kwargs):
                broadcasts.append((event, data))

        monkeypatch.setattr(generation_queue, "_websocket_manager", _FakeWS())

        # Intercept the session used by _handle_batch_job_completion so that right
        # after it reads all batch jobs (while retried_failed is still 'failed'),
        # a concurrent retry commits retried_failed -> 'queued' in another session.
        real_session_maker = db.async_session_maker
        retry_triggered = False

        class _RacingSessionCtx:
            def __init__(self):
                self._ctx = real_session_maker()
                self._session = None

            async def __aenter__(self):
                self._session = await self._ctx.__aenter__()
                real_execute = self._session.execute

                async def racing_execute(stmt, *args, **kwargs):
                    nonlocal retry_triggered
                    res = await real_execute(stmt, *args, **kwargs)
                    if not retry_triggered:
                        retry_triggered = True
                        async with real_session_maker() as retry_session:
                            await retry_generation_job(retried_id, session=retry_session)
                    return res

                self._session.execute = racing_execute
                return self._session

            async def __aexit__(self, exc_type, exc, tb):
                return await self._ctx.__aexit__(exc_type, exc, tb)

        monkeypatch.setattr(db, "async_session_maker", lambda: _RacingSessionCtx())

        await generation_queue._handle_batch_job_completion(
            job=finishing_job,
            media_item=None,
            profile_id=profile_id,
        )

        # Verify: retried job survived as queued with intact prompt & _is_retry,
        # settlement deferred (unretried sibling not prematurely scrubbed, no batch_completed yet).
        async with real_session_maker() as check_session:
            retried_row = await check_session.get(GenerationJob, retried_id)
            assert retried_row is not None
            assert retried_row.status == "queued"
            retried_params = json.loads(retried_row.parameters)
            assert retried_params.get("prompt") == "keep me on retry"
            assert retried_params.get("_scrubbed") is not True
            assert retried_params.get("_is_retry") is True

            unretried_row = await check_session.get(GenerationJob, unretried_id)
            assert unretried_row is not None
            assert unretried_row.status == "failed"
            assert json.loads(unretried_row.parameters).get("prompt") == "scrub me"

        assert [data for ev, data in broadcasts if ev == "batch_completed"] == []

        # Once the retried job finishes, settlement completes, scrubs unretried_failed,
        # and broadcasts batch_completed with scrubbed_job_ids=[unretried_id].
        async with real_session_maker() as complete_session:
            retried_row = await complete_session.get(GenerationJob, retried_id)
            assert retried_row is not None
            retried_row.status = "completed"
            retried_row.completed_at = datetime.utcnow()
            await complete_session.commit()

        await generation_queue._handle_batch_job_completion(
            job=retried_row,
            media_item=None,
            profile_id=profile_id,
        )

        async with real_session_maker() as check_session:
            unretried_row = await check_session.get(GenerationJob, unretried_id)
            assert unretried_row is not None
            unretried_params = json.loads(unretried_row.parameters)
            assert unretried_params.get("_scrubbed") is True
            assert "prompt" not in unretried_params

        completed_events = [data for ev, data in broadcasts if ev == "batch_completed"]
        assert len(completed_events) == 1
        assert completed_events[0]["scrubbed_job_ids"] == [unretried_id]

    @pytest.mark.asyncio
    async def test_s26_retry_race_defers_output_set_container_finalization(
        self, db_session, tmp_path: Path, monkeypatch
    ):
        from database import Asset
        from routes.generation import retry_generation_job

        profile_id, _, db = _current_profile_and_db()
        now = datetime.utcnow()
        batch_id = "batch-s26-container-defer"

        img1 = tmp_path / "s26_1.png"
        img2 = tmp_path / "s26_2.png"
        hash1 = _write_png(img1, (10, 20, 30))
        hash2 = _write_png(img2, (40, 50, 60))

        async with db_session() as session:
            media2 = await create_media_item(session, file_path=str(img2), file_hash=hash2)
            job1 = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=2,
                parameters=json.dumps({"prompt": "retry me", "seed": 1, "_batch_index": 0}),
                error="transient error",
                folder_path=str(tmp_path),
                created_at=now - timedelta(minutes=2),
                completed_at=now - timedelta(minutes=1),
            )
            job2 = GenerationJob(
                status="completed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=2,
                result_media_id=media2.id,
                parameters=json.dumps({"prompt": "ok", "seed": 2, "_batch_index": 1}),
                folder_path=str(tmp_path),
                created_at=now - timedelta(minutes=2),
                completed_at=now,
            )
            session.add_all([job1, job2])
            await session.commit()
            job1_id = job1.id

        generation_queue = get_generation_queue()
        broadcasts: list[tuple[str, dict]] = []

        class _FakeWS:
            async def broadcast(self, event: str, data: dict, **_kwargs):
                broadcasts.append((event, data))

        monkeypatch.setattr(generation_queue, "_websocket_manager", _FakeWS())

        real_session_maker = db.async_session_maker
        retry_triggered = False

        class _RacingSessionCtx:
            def __init__(self):
                self._ctx = real_session_maker()
                self._session = None

            async def __aenter__(self):
                self._session = await self._ctx.__aenter__()
                real_execute = self._session.execute

                async def racing_execute(stmt, *args, **kwargs):
                    nonlocal retry_triggered
                    res = await real_execute(stmt, *args, **kwargs)
                    if not retry_triggered:
                        retry_triggered = True
                        async with real_session_maker() as retry_session:
                            await retry_generation_job(job1_id, session=retry_session)
                    return res

                self._session.execute = racing_execute
                return self._session

            async def __aexit__(self, exc_type, exc, tb):
                return await self._ctx.__aexit__(exc_type, exc, tb)

        monkeypatch.setattr(db, "async_session_maker", lambda: _RacingSessionCtx())

        # Job 2 finishes while job 1 is concurrently retried: container finalization MUST defer.
        await generation_queue._handle_batch_job_completion(
            job=job2,
            media_item=media2,
            profile_id=profile_id,
        )

        async with real_session_maker() as check_session:
            premature = (
                await check_session.execute(
                    select(Asset).where(
                        Asset.origin_type == "generation_batch",
                        Asset.origin_id == batch_id,
                    )
                )
            ).scalar_one_or_none()
            assert premature is None

        assert [data for ev, data in broadcasts if ev == "batch_completed"] == []

        # Now the retried job 1 succeeds: settlement finalizes cleanly with both members!
        async with real_session_maker() as finish_session:
            media1 = await create_media_item(finish_session, file_path=str(img1), file_hash=hash1)
            retried_job = await finish_session.get(GenerationJob, job1_id)
            assert retried_job is not None
            retried_job.status = "completed"
            retried_job.result_media_id = media1.id
            retried_job.completed_at = datetime.utcnow()
            await finish_session.commit()

        await generation_queue._handle_batch_job_completion(
            job=retried_job,
            media_item=media1,
            profile_id=profile_id,
        )

        async with real_session_maker() as check_session:
            from database import ContainerMember

            finalized = (
                await check_session.execute(
                    select(Asset).where(
                        Asset.origin_type == "generation_batch",
                        Asset.origin_id == batch_id,
                    )
                )
            ).scalar_one_or_none()
            assert finalized is not None
            assert finalized.current_revision_id is not None
            members = list(
                await check_session.scalars(
                    select(ContainerMember)
                    .where(ContainerMember.container_revision_id == finalized.current_revision_id)
                    .order_by(ContainerMember.member_order.asc())
                )
            )
            assert [m.embedded_media_id for m in members] == [media1.id, media2.id]

        completed_events = [data for ev, data in broadcasts if ev == "batch_completed"]
        assert len(completed_events) == 1
        assert completed_events[0]["status"] == "completed"
        assert completed_events[0]["result_asset_id"] == finalized.id

    @pytest.mark.asyncio
    async def test_s28_scrub_broadcast_fires_even_if_container_finalization_raises(
        self, db_session, tmp_path: Path, monkeypatch
    ):
        profile_id, _, db = _current_profile_and_db()
        now = datetime.utcnow()
        batch_id = "batch-s28-finalize-boom"

        img2 = tmp_path / "s28_2.png"
        hash2 = _write_png(img2, (70, 80, 90))

        async with db_session() as session:
            media2 = await create_media_item(session, file_path=str(img2), file_hash=hash2)
            failed_job = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=2,
                parameters=json.dumps({"prompt": "secret prompt", "_batch_index": 0}),
                error="boom",
                folder_path=str(tmp_path),
                created_at=now - timedelta(minutes=2),
                completed_at=now - timedelta(minutes=1),
            )
            done_job = GenerationJob(
                status="completed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id=batch_id,
                batch_total=2,
                result_media_id=media2.id,
                parameters=json.dumps({"prompt": "ok", "_batch_index": 1}),
                folder_path=str(tmp_path),
                created_at=now - timedelta(minutes=2),
                completed_at=now,
            )
            session.add_all([failed_job, done_job])
            await session.commit()
            failed_id = failed_job.id

        generation_queue = get_generation_queue()
        broadcasts: list[tuple[str, dict]] = []

        class _FakeWS:
            async def broadcast(self, event: str, data: dict, **_kwargs):
                broadcasts.append((event, data))

        monkeypatch.setattr(generation_queue, "_websocket_manager", _FakeWS())

        async def _boom(**_kwargs):
            raise RuntimeError("simulated finalization failure")

        monkeypatch.setattr(generation_queue, "_finalize_batch_container_asset", _boom)

        with pytest.raises(RuntimeError, match="simulated finalization failure"):
            await generation_queue._handle_batch_job_completion(
                job=done_job,
                media_item=media2,
                profile_id=profile_id,
            )

        # Even though container finalization raised and batch_completed was not sent,
        # generation_jobs_scrubbed WAS broadcast immediately after the scrub committed.
        assert [data for ev, data in broadcasts if ev == "batch_completed"] == []
        scrub_events = [data for ev, data in broadcasts if ev == "generation_jobs_scrubbed"]
        assert len(scrub_events) == 1
        assert scrub_events[0]["job_ids"] == [failed_id]

    @pytest.mark.asyncio
    async def test_s17_periodic_cleanup_broadcasts_scrubbed_ids_and_ws_summary_preserves_inputs_scrubbed(
        self, db_session, monkeypatch
    ):
        from utils.websocket import _JOB_SUMMARY_FIELDS, _job_summary

        assert "inputs_scrubbed" in _JOB_SUMMARY_FIELDS
        summary = _job_summary(
            {
                "job": {
                    "id": 42,
                    "status": "cancelled",
                    "parameters": '{"_scrubbed":true}',
                    "inputs_scrubbed": True,
                }
            }
        )
        assert summary["job"]["inputs_scrubbed"] is True
        assert "parameters" not in summary["job"]

        now = datetime.utcnow()
        async with db_session() as session:
            failed_row = GenerationJob(
                status="failed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-s17-cleanup-ws",
                batch_total=2,
                parameters=json.dumps({"prompt": "cleanup secret", "_batch_presentation_only": True}),
                error="boom",
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            done_row = GenerationJob(
                status="completed",
                generator_type="comfyui",
                generator_name="test-gen",
                model_name="test-model",
                tool_id="comfy:test",
                batch_id="batch-s17-cleanup-ws",
                batch_total=2,
                parameters=json.dumps({"prompt": "ok"}),
                folder_path="/tmp/test-gen",
                created_at=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
            )
            session.add_all([failed_row, done_row])
            await session.commit()
            failed_id = failed_row.id

        generation_queue = get_generation_queue()
        broadcasts: list[tuple[str, dict]] = []

        class _FakeWS:
            async def broadcast(self, event: str, data: dict, **_kwargs):
                broadcasts.append((event, data))

        monkeypatch.setattr(generation_queue, "_websocket_manager", _FakeWS())
        await generation_queue.purge_failed_and_cancelled_jobs(now=now)

        scrub_events = [data for ev, data in broadcasts if ev == "generation_jobs_scrubbed"]
        assert len(scrub_events) == 1
        assert failed_id in scrub_events[0]["job_ids"]

