"""Phase 3 (Item 18) — One-Time Privacy Upgrade Sweep regression tests.

Covers every per-profile and install-level upgrade sweep operation, safety
invariants (preserving live & in-Trash media/assets, active chats, active
WorkingDocument stacks, active jobs, and config.yaml Fluent settings), raw
SQLite freed-page reclamation via PRAGMA secure_delete=ON + VACUUM,
deletion_epoch bump, crash-safety, and idempotency.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, text

import app_dirs
import workspace_service
from asset_service import create_asset_from_media
from config import FolderConfig, ProfileConfig, get_settings
from core.profile_context import ProfileScope, get_current_profile
from database import (
    Asset,
    Base,
    Chat,
    ChatItem,
    Database,
    DatabaseMeta,
    Flow,
    GenerationJob,
    LLMTrace,
    ManagedArtifact,
    MediaAction,
    MediaItem,
    MediaThumbnailCache,
    PostProcessingChainRun,
    Project,
    ToolState,
    WorkingDocument,
    WorkspaceDoc,
    WorkspaceMigration,
)
from database_registry import get_database_registry
from deletion_epoch import get_deletion_epoch
from flow_runtime.equation_store import EquationStore
from flow_runtime.paths import get_equation_store_dir, get_flows_root
from flow_runtime.state_db import create_flow_state_db
from privacy_upgrade_sweep import (
    INSTALL_SWEEP_MARKER_FILENAME,
    PRIVACY_SWEEP_META_KEY,
    is_install_swept,
    is_profile_swept,
    run_install_privacy_upgrade_sweep,
    run_privacy_upgrade_sweep,
    run_privacy_upgrade_sweep_for_profile,
)
from tests.helpers.media import create_media_item


def _current_profile_and_db():
    settings = get_settings()
    profile_id = get_current_profile() or settings.profiles[0].id
    db = get_database_registry().get_database(profile_id)
    profile = settings.get_profile(profile_id)
    return profile_id, profile, db


async def _reset_sweep_markers(db, *, reset_install: bool = True) -> None:
    async with db.async_session_maker() as session:
        await session.execute(
            delete(DatabaseMeta).where(DatabaseMeta.key == PRIVACY_SWEEP_META_KEY)
        )
        await session.commit()
    if reset_install:
        marker = app_dirs.get_data_dir() / INSTALL_SWEEP_MARKER_FILENAME
        marker.unlink(missing_ok=True)


def _create_dummy_file(path: Path, content: bytes = b"dummy-image-bytes") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


class TestPhase3DiskAndWorkspaceSweep:
    @pytest.mark.asyncio
    async def test_pre_migration_backups_and_legacy_fluent_cache_removed_config_untouched(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        profile_dir = app_dirs.get_profile_dir(profile_id)
        data_dir = app_dirs.get_data_dir()
        db_dir = Path(db.db_path).parent

        # Pre-migration DB snapshots + WAL/SHM companions in profile dir, DB dir, and root data dir
        backups = [
            profile_dir / "stimma.db.pre-migration",
            profile_dir / "stimma.db.pre-migration-wal",
            profile_dir / "stimma.db.pre-migration-shm",
            db_dir / "old_test.db.pre-migration",
            data_dir / "legacy_root.db.pre-migration",
            data_dir / "legacy_root.db.pre-migration-wal",
        ]
        for b in backups:
            _create_dummy_file(b, b"historical pre-migration bytes")

        # Legacy Fluent disk caches (per-profile and legacy root)
        profile_fluent = profile_dir / "prompt_programs" / "variants.jsonl"
        root_fluent = data_dir / "prompt_programs" / "sessions.json"
        _create_dummy_file(profile_fluent, b'{"prompt":"secret fluent prompt"}')
        _create_dummy_file(root_fluent, b'{"seed":123}')

        # config.yaml with Fluent settings must remain untouched
        config_path = data_dir / "config.yaml"
        config_content = "fluent:\n  people_from: [library]\n  fix_model: default\n"
        had_config = config_path.exists()
        original_config = config_path.read_text(encoding="utf-8") if had_config else None
        if not had_config:
            config_path.write_text(config_content, encoding="utf-8")
        before_config_bytes = config_path.read_bytes()

        try:
            report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
            profile_stats = report["profiles"][profile_id]
            install_stats = report["install"]

            assert profile_stats.skipped is False
            assert profile_stats.pre_migration_removed >= 4
            assert profile_stats.fluent_cache_removed is True
            assert install_stats is not None and install_stats.skipped is False
            assert install_stats.pre_migration_removed >= 2
            assert install_stats.legacy_fluent_removed is True

            for b in backups:
                assert not b.exists(), f"expected removed: {b}"
            assert not (profile_dir / "prompt_programs").exists()
            assert not (data_dir / "prompt_programs").exists()
            assert Path(db.db_path).exists()
            assert config_path.read_bytes() == before_config_bytes
        finally:
            if not had_config:
                config_path.unlink(missing_ok=True)
            elif original_config is not None:
                config_path.write_text(original_config, encoding="utf-8")

    @pytest.mark.asyncio
    async def test_image_stacks_orphans_deleted_live_and_trashed_preserved_and_registered(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        profile_dir = app_dirs.get_profile_dir(profile_id)
        stacks_root = profile_dir / "image_stacks"
        stacks_root.mkdir(parents=True, exist_ok=True)

        live_file = tmp_path / "live_stack_img.png"
        trashed_file = tmp_path / "trashed_stack_img.png"
        _create_dummy_file(live_file, b"live-png")
        _create_dummy_file(trashed_file, b"trashed-png")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            trashed_media = await create_media_item(session, file_path=str(trashed_file))
            live_asset = await create_asset_from_media(session, media_id=live_media.id)
            trashed_asset = await create_asset_from_media(session, media_id=trashed_media.id)
            trashed_media.deleted_at = datetime.utcnow()
            trashed_asset.state = "trashed"
            trashed_asset.deleted_at = datetime.utcnow()

            live_doc = WorkingDocument(
                asset_id=live_asset.id,
                base_revision_id=live_asset.current_revision_id,
                editor_type="image_stack",
                state_locator=None,  # Pre-Phase-1/2 untracked stack
            )
            trashed_doc = WorkingDocument(
                asset_id=trashed_asset.id,
                base_revision_id=trashed_asset.current_revision_id,
                editor_type="image_stack",
                state_locator=None,
            )
            session.add_all([live_doc, trashed_doc])
            await session.commit()
            live_doc_id = live_doc.id
            trashed_doc_id = trashed_doc.id

        live_stack_dir = stacks_root / str(live_doc_id)
        trashed_stack_dir = stacks_root / str(trashed_doc_id)
        orphan_stack_dir = stacks_root / "999888"
        _create_dummy_file(live_stack_dir / "manifest.json", b'{"layers":[]}')
        _create_dummy_file(trashed_stack_dir / "manifest.json", b'{"layers":[]}')
        _create_dummy_file(orphan_stack_dir / "manifest.json", b'{"secret":"deleted"}')

        stats = await run_privacy_upgrade_sweep_for_profile(profile_id)
        assert stats.orphan_stacks_removed == 1
        assert stats.stacks_registered == 2
        assert not orphan_stack_dir.exists()
        assert live_stack_dir.is_dir()
        assert trashed_stack_dir.is_dir()

        async with db_session() as session:
            arts = list(
                await session.scalars(
                    select(ManagedArtifact).where(
                        ManagedArtifact.owner_kind == "working_document",
                        ManagedArtifact.artifact_kind == "image_stack_dir",
                        ManagedArtifact.deleted_at.is_(None),
                    )
                )
            )
            tracked_doc_ids = {int(a.owner_id) for a in arts}
            assert live_doc_id in tracked_doc_ids
            assert trashed_doc_id in tracked_doc_ids

    @pytest.mark.asyncio
    async def test_chat_workspaces_per_profile_project_and_legacy_shared_with_collision_safety(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        profile_dir = app_dirs.get_profile_dir(profile_id)
        data_dir = app_dirs.get_data_dir()
        cache_dir = app_dirs.get_cache_dir()

        async with db_session() as session:
            live_chat = Chat(name="Surviving chat")
            project = Project(name="Live Project", description="", root_path=None)
            session.add_all([live_chat, project])
            await session.flush()
            project_chat = Chat(name="Project chat", project_id=project.id)
            session.add(project_chat)
            await session.commit()
            live_chat_id = live_chat.id
            project_id = project.id
            project_chat_id = project_chat.id

        # Second profile in registry owning chat ID 777777 to verify multi-profile collision protection
        second_profile_id = "other_profile_p3"
        second_db_path = tmp_path / "other_profile_p3.db"
        second_db = Database(db_path=str(second_db_path))
        async with second_db.async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await second_db.init_db()
        async with second_db.async_session_maker() as s2:
            s2.add(Chat(id=777777, name="Other profile chat"))
            await s2.commit()

        registry = get_database_registry()
        second_profile_cfg = ProfileConfig(
            id=second_profile_id, name="Other Profile", database=str(second_db_path), folders=[]
        )
        registry.register_profile(second_profile_cfg)
        registry._databases[second_profile_id] = second_db

        try:
            # Per-profile surviving & orphaned workspaces
            live_ws = profile_dir / "chats" / str(live_chat_id) / "workspace" / "keep.txt"
            orphan_ws = profile_dir / "chats" / "888881" / "workspace" / "secret.txt"
            orphan_cache_ws = cache_dir / "profiles" / profile_id / "workspaces" / "888882" / "secret.txt"
            proj_live_ws = profile_dir / "projects" / str(project_id) / "chats" / str(project_chat_id) / "workspace" / "keep.txt"
            proj_orphan_ws = profile_dir / "projects" / str(project_id) / "chats" / "888883" / "workspace" / "secret.txt"

            # Legacy shared workspaces
            legacy_orphan_chats = data_dir / "chats" / "888884" / "workspace" / "secret.txt"
            legacy_orphan_cache = cache_dir / "workspaces" / "888885" / "secret.txt"
            legacy_orphan_proj = data_dir / "projects" / "50" / "chats" / "888886" / "workspace" / "secret.txt"
            legacy_other_profile_chat = data_dir / "chats" / "777777" / "workspace" / "belong_to_other.txt"

            for p in (
                live_ws,
                orphan_ws,
                orphan_cache_ws,
                proj_live_ws,
                proj_orphan_ws,
                legacy_orphan_chats,
                legacy_orphan_cache,
                legacy_orphan_proj,
                legacy_other_profile_chat,
            ):
                _create_dummy_file(p, b"ws-data")

            report = await run_privacy_upgrade_sweep(profile_ids=[profile_id, second_profile_id])
            assert report["profiles"][profile_id].orphan_workspaces_removed >= 3
            assert report["install"] is not None
            assert report["install"].legacy_workspaces_removed >= 3

            # Surviving workspaces intact
            assert live_ws.exists()
            assert proj_live_ws.exists()
            assert legacy_other_profile_chat.exists()

            # Orphaned workspaces gone
            assert not (profile_dir / "chats" / "888881").exists()
            assert not (cache_dir / "profiles" / profile_id / "workspaces" / "888882").exists()
            assert not (profile_dir / "projects" / str(project_id) / "chats" / "888883").exists()
            assert not (data_dir / "chats" / "888884").exists()
            assert not (cache_dir / "workspaces" / "888885").exists()
            assert not (data_dir / "projects" / "50" / "chats" / "888886").exists()
        finally:
            await registry.unregister_profile(second_profile_id)

    @pytest.mark.asyncio
    async def test_untracked_caches_receipts_and_orphan_uploads_sweep(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, profile_cfg, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        cache_dir = app_dirs.get_cache_dir()
        settings = get_settings()
        upload_dir = Path(settings.get_upload_directory())
        upload_dir.mkdir(parents=True, exist_ok=True)

        # Untracked derived cache directories + stray vision JPEGs
        cache_targets = [
            cache_dir / "reference-prep-cache" / "old.png",
            cache_dir / "frame-strip-cache" / "strip.jpg",
            cache_dir / "controlnet-cache" / "depth.png",
            cache_dir / "package-runs" / profile_id / "run1" / "out.png",
            cache_dir / "package-renders" / profile_id / "render1" / "preview.png",
            cache_dir / "agent-vision" / "vision_temp.jpg",
            cache_dir / "stray_vision_frame.jpg",
            cache_dir / "stray_vision_frame2.JPEG",
        ]
        for p in cache_targets:
            _create_dummy_file(p, b"stale-cache-bytes")

        # Legitimate thumbnail cache outside purged subdirs must survive
        keep_thumb = cache_dir / "thumbnails" / "keep_thumb.webp"
        _create_dummy_file(keep_thumb, b"keep-thumb")

        # Orphaned & live .stp-receipts
        staging_gen = app_dirs.get_managed_staging_dir(profile_id, "generated")
        live_receipt_dir = staging_gen / ".stp-receipts" / "live_key"
        live_receipt_file = live_receipt_dir / "output_0.png"
        orphan_receipt_dir = staging_gen / ".stp-receipts" / "orphan_key"
        orphan_receipt_file = orphan_receipt_dir / "deleted_0.png"
        shared_orphan_receipt = upload_dir / ".stp-receipts" / "old_upload_key" / "gone.png"
        _create_dummy_file(live_receipt_file, b"live-receipt")
        _create_dummy_file(orphan_receipt_file, b"orphan-receipt")
        _create_dummy_file(shared_orphan_receipt, b"shared-orphan-receipt")

        # Live vs orphan uploads in upload_directory
        referenced_upload = upload_dir / "referenced_live_upload.png"
        tool_referenced_upload = upload_dir / "referenced_by_toolstate.png"
        orphan_upload = upload_dir / "orphan_deleted_upload.png"
        _create_dummy_file(referenced_upload, b"live-upload")
        _create_dummy_file(tool_referenced_upload, b"tool-upload")
        _create_dummy_file(orphan_upload, b"orphan-upload")

        stale_cache_path = str(cache_dir / "frame-strip-cache" / "strip.jpg")
        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(referenced_upload))
            session.add(
                ManagedArtifact(
                    artifact_kind="generation_receipt_file",
                    owner_kind="media_item",
                    owner_id=str(live_media.id),
                    media_id=live_media.id,
                    locator=str(live_receipt_file),
                    state="available",
                )
            )
            session.add(
                ToolState(
                    full_tool_id="comfyui:inpaint",
                    state=json.dumps({"inputImages": [{"path": str(tool_referenced_upload)}]}),
                )
            )
            session.add(
                MediaThumbnailCache(
                    media_id=live_media.id,
                    cache_path=stale_cache_path,
                )
            )
            await session.commit()
            live_media_id = live_media.id

        report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
        install_stats = report["install"]
        assert install_stats is not None
        assert install_stats.cache_dirs_purged == 6
        assert install_stats.vision_jpegs_removed == 2
        assert install_stats.orphan_uploads_removed >= 1
        assert install_stats.stale_thumbnail_cache_rows_removed >= 1

        for p in cache_targets:
            assert not p.exists(), f"expected cache removed: {p}"
        assert keep_thumb.exists()
        assert live_receipt_file.exists()
        assert not orphan_receipt_dir.exists()
        assert not shared_orphan_receipt.exists()
        assert referenced_upload.exists()
        assert tool_referenced_upload.exists()
        assert not orphan_upload.exists()

        async with db_session() as session:
            remaining_thumb = await session.scalar(
                select(MediaThumbnailCache).where(
                    MediaThumbnailCache.media_id == live_media_id,
                    MediaThumbnailCache.cache_path == stale_cache_path,
                )
            )
            assert remaining_thumb is None

    @pytest.mark.asyncio
    async def test_upload_sweep_skips_when_upload_dir_overlaps_source_folder(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, profile_cfg, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        settings = get_settings()
        upload_dir = Path(settings.get_upload_directory())
        upload_dir.mkdir(parents=True, exist_ok=True)
        user_file = upload_dir / "user_library_photo.png"
        _create_dummy_file(user_file, b"important-user-file")

        orig_folders = list(profile_cfg.folders or [])
        profile_cfg.folders = [FolderConfig(path=str(upload_dir))]
        try:
            stats = await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert stats.orphan_uploads_removed == 0
            assert user_file.exists()
        finally:
            profile_cfg.folders = orig_folders
            user_file.unlink(missing_ok=True)


class TestPhase3DatabaseAndFlowSweep:
    @pytest.mark.asyncio
    async def test_db_residue_cleanup_and_trash_active_preservation(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_path = tmp_path / "db_live.png"
        trashed_path = tmp_path / "db_trashed.png"
        _create_dummy_file(live_path, b"live-bytes")
        _create_dummy_file(trashed_path, b"trashed-bytes")
        deleted_managed_path = str(app_dirs.get_profile_dir(profile_id) / "gone_deleted.png")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_path))
            trashed_media = await create_media_item(session, file_path=str(trashed_path))
            live_asset = await create_asset_from_media(session, media_id=live_media.id)
            trashed_asset = await create_asset_from_media(session, media_id=trashed_media.id)
            trashed_media.deleted_at = datetime.utcnow()
            trashed_asset.state = "trashed"
            trashed_asset.deleted_at = datetime.utcnow()

            live_chat = Chat(name="Active chat")
            cleared_chat = Chat(name="Cleared chat with 0 items")
            session.add_all([live_chat, cleared_chat])
            await session.flush()
            live_item = ChatItem(
                chat_id=live_chat.id,
                item_type="tool_call",
                tool_name="search",
                tool_call_id="tc-live",
            )
            session.add(live_item)

            # 1. workspace_migrations with historical full payload & dropped keys
            mig = WorkspaceMigration(
                client_id="legacy-client-1",
                applied=True,
                payload=json.dumps({
                    "meta": {"kind": "electron", "secret_host": "private"},
                    "docs": [{"namespace": "kv", "key": "chat_99_draft", "value": "deleted secret"}],
                }),
                stats=json.dumps({"applied": 1, "dropped": ["secret_dropped_key"]}),
            )
            session.add(mig)

            # 2. workspace_docs: expired closed tab, fresh closed tab, orphan chat draft, live chat draft, blob
            old_ts = datetime.utcnow() - timedelta(minutes=15)
            fresh_ts = datetime.utcnow() - timedelta(seconds=30)
            blob_dir = workspace_service.blob_dir(profile_id)
            blob_dir.mkdir(parents=True, exist_ok=True)
            live_blob_digest = "a" * 64
            orphan_blob_digest = "b" * 64
            _create_dummy_file(blob_dir / live_blob_digest, b"live-blob")
            _create_dummy_file(blob_dir / orphan_blob_digest, b"orphan-blob")

            session.add_all([
                WorkspaceDoc(
                    namespace=workspace_service.TAB,
                    key="tool:flux:i:expired",
                    value=json.dumps({"id": "tool:flux:i:expired"}),
                    rev=1,
                    deleted_at=old_ts,
                ),
                WorkspaceDoc(
                    namespace=workspace_service.TAB,
                    key="tool:flux:i:fresh",
                    value=json.dumps({"id": "tool:flux:i:fresh"}),
                    rev=1,
                    deleted_at=fresh_ts,
                ),
                WorkspaceDoc(
                    namespace=workspace_service.KV,
                    key="chat_999111_draft",
                    value=json.dumps({"text": "deleted chat draft"}),
                    rev=1,
                ),
                WorkspaceDoc(
                    namespace=workspace_service.KV,
                    key="chat_999111_draft_attachments",
                    value=json.dumps({"files": ["deleted.png"]}),
                    rev=1,
                ),
                WorkspaceDoc(
                    namespace=workspace_service.KV,
                    key=f"chat_{live_chat.id}_draft",
                    value=json.dumps({"text": "live chat draft"}),
                    rev=1,
                ),
                WorkspaceDoc(
                    namespace=workspace_service.BLOB,
                    key="tool_flux__i_live_mask",
                    value=json.dumps({"hash": live_blob_digest, "size": 9}),
                    rev=1,
                ),
            ])

            # 3. generation_jobs (dangling FK IDs are patched below via raw sqlite3 with foreign_keys=OFF)
            def _make_job(**kwargs) -> GenerationJob:
                defaults = dict(
                    tool_id="comfyui:flux",
                    generator_type="comfyui",
                    generator_name="local",
                    model_name="flux",
                    folder_path=str(tmp_path),
                )
                defaults.update(kwargs)
                return GenerationJob(**defaults)

            orphan_single_job = _make_job(
                status="completed",
                result_media_id=live_media.id,
                parameters=json.dumps({"prompt": "orphan single"}),
            )
            orphan_multi_job = _make_job(
                status="completed",
                result_media_id=live_media.id,
                result_media_ids=json.dumps([999002, 999003]),
                parameters=json.dumps({"prompt": "orphan multi"}),
            )
            surviving_multi_job = _make_job(
                status="completed",
                result_media_id=live_media.id,
                result_media_ids=json.dumps([999004, live_media.id]),
                parameters=json.dumps({
                    "prompt": "keep live output",
                    "source_media_id": 999005,
                    "input_media_ids": [999005, live_media.id],
                    "deleted_ref": deleted_managed_path,
                }),
            )
            trashed_job = _make_job(
                status="completed",
                result_media_id=trashed_media.id,
                parameters=json.dumps({"prompt": "trashed media job"}),
            )
            active_job = _make_job(
                status="processing",
                parameters=json.dumps({"prompt": "currently running"}),
            )
            standalone_failed_job = _make_job(
                status="failed",
                parameters=json.dumps({"prompt": "failed secret"}),
            )
            standalone_cancelled_job = _make_job(
                status="cancelled",
                parameters=json.dumps({"prompt": "cancelled secret"}),
            )
            batch_live_job = _make_job(
                status="completed",
                batch_id="batch-keep",
                batch_total=2,
                result_media_id=live_media.id,
                parameters=json.dumps({"prompt": "batch winner"}),
            )
            batch_failed_sibling = _make_job(
                status="failed",
                batch_id="batch-keep",
                batch_total=2,
                parameters=json.dumps({"prompt": "sibling secret prompt", "seed": 42}),
            )
            batch_all_failed = _make_job(
                status="failed",
                batch_id="batch-dead",
                batch_total=1,
                parameters=json.dumps({"prompt": "dead batch secret"}),
            )
            session.add_all([
                orphan_single_job,
                orphan_multi_job,
                surviving_multi_job,
                trashed_job,
                active_job,
                standalone_failed_job,
                standalone_cancelled_job,
                batch_live_job,
                batch_failed_sibling,
                batch_all_failed,
            ])

            # 4. postprocessing_chain_runs
            orphan_run = PostProcessingChainRun(
                job_id=1001,
                base_media_id=live_media.id,
                chain=json.dumps([{"tool_id": "upscale"}]),
                step_count=1,
                status="completed",
                final_media_id=live_media.id,
                step_results=json.dumps([{"media_id": 999011, "status": "completed"}]),
            )
            partial_run = PostProcessingChainRun(
                job_id=1002,
                base_media_id=live_media.id,
                chain=json.dumps([{"tool_id": "upscale"}, {"tool_id": "sharpen"}]),
                step_count=2,
                status="completed",
                last_good_media_id=live_media.id,
                final_media_id=live_media.id,
                step_results=json.dumps([
                    {"media_id": live_media.id, "status": "completed"},
                    {"media_id": 999012, "status": "completed"},
                ]),
            )
            trashed_run = PostProcessingChainRun(
                job_id=1003,
                base_media_id=trashed_media.id,
                chain=json.dumps([{"tool_id": "upscale"}]),
                step_count=1,
                status="completed",
                final_media_id=trashed_media.id,
            )
            session.add_all([orphan_run, partial_run, trashed_run])

            # 5. media_actions
            orphan_action_mid = MediaAction(media_id=live_media.id, action="upscale")
            orphan_action_aid = MediaAction(asset_id=live_asset.id, action="edit")
            orphan_action_detail = MediaAction(
                media_id=live_media.id,
                action="remix",
                detail=json.dumps({"result_media_id": 999022}),
            )
            live_action = MediaAction(
                media_id=live_media.id,
                asset_id=live_asset.id,
                action="upscale",
            )
            trashed_action = MediaAction(
                media_id=trashed_media.id,
                asset_id=trashed_asset.id,
                action="upscale",
            )
            session.add_all([
                orphan_action_mid,
                orphan_action_aid,
                orphan_action_detail,
                live_action,
                trashed_action,
            ])

            # 6. ToolState referencing live, trashed, and deleted media
            tool_state = ToolState(
                full_tool_id="comfyui:edit_p3",
                state=json.dumps({
                    "inputImages": [
                        {"media_id": 999030, "path": deleted_managed_path},
                        {"media_id": live_media.id, "path": str(live_path)},
                        {"media_id": trashed_media.id, "path": str(trashed_path)},
                    ],
                    "remixSource": {"media_id": 999031},
                    "maskDataUrl": "data:image/png;base64,OLDMASK",
                }),
            )
            session.add(tool_state)

            # 7. LLMTrace rows: deleted chat, cleared chat, deleted tool_call_id, live tool_call_id
            trace_deleted_chat = LLMTrace(
                chat_id=live_chat.id, trace_type="planner", messages="[]", model="gpt"
            )
            trace_cleared_chat = LLMTrace(
                chat_id=cleared_chat.id, trace_type="planner", messages="[]", model="gpt"
            )
            trace_orphan_tc = LLMTrace(
                chat_id=live_chat.id,
                tool_call_id="tc-deleted",
                trace_type="planner",
                messages="[]",
                model="gpt",
            )
            trace_live = LLMTrace(
                chat_id=live_chat.id,
                tool_call_id="tc-live",
                trace_type="planner",
                messages="[]",
                model="gpt",
            )
            session.add_all([trace_deleted_chat, trace_cleared_chat, trace_orphan_tc, trace_live])

            await session.commit()

            ids = {
                "live_media": live_media.id,
                "trashed_media": trashed_media.id,
                "live_chat": live_chat.id,
                "mig": mig.id,
                "orphan_single_job": orphan_single_job.id,
                "orphan_multi_job": orphan_multi_job.id,
                "surviving_multi_job": surviving_multi_job.id,
                "trashed_job": trashed_job.id,
                "active_job": active_job.id,
                "standalone_failed_job": standalone_failed_job.id,
                "standalone_cancelled_job": standalone_cancelled_job.id,
                "batch_live_job": batch_live_job.id,
                "batch_failed_sibling": batch_failed_sibling.id,
                "batch_all_failed": batch_all_failed.id,
                "orphan_run": orphan_run.id,
                "partial_run": partial_run.id,
                "trashed_run": trashed_run.id,
                "orphan_action_mid": orphan_action_mid.id,
                "orphan_action_aid": orphan_action_aid.id,
                "orphan_action_detail": orphan_action_detail.id,
                "live_action": live_action.id,
                "trashed_action": trashed_action.id,
                "trace_deleted_chat": trace_deleted_chat.id,
                "trace_cleared_chat": trace_cleared_chat.id,
                "trace_orphan_tc": trace_orphan_tc.id,
                "trace_live": trace_live.id,
            }

        # Patch simulated historical pre-upgrade dangling FK references outside SQLAlchemy transactions
        with sqlite3.connect(str(db.db_path)) as raw_conn:
            raw_conn.execute("PRAGMA foreign_keys = OFF")
            raw_conn.execute(
                "UPDATE generation_jobs SET result_media_id = 999001 WHERE id = ?",
                (ids["orphan_single_job"],),
            )
            raw_conn.execute(
                "UPDATE generation_jobs SET result_media_id = 999002 WHERE id = ?",
                (ids["orphan_multi_job"],),
            )
            raw_conn.execute(
                "UPDATE generation_jobs SET result_media_id = 999004 WHERE id = ?",
                (ids["surviving_multi_job"],),
            )
            raw_conn.execute(
                "UPDATE postprocessing_chain_runs SET base_media_id = 999010, final_media_id = 999011 WHERE id = ?",
                (ids["orphan_run"],),
            )
            raw_conn.execute(
                "UPDATE postprocessing_chain_runs SET final_media_id = 999012 WHERE id = ?",
                (ids["partial_run"],),
            )
            raw_conn.execute(
                "UPDATE media_actions SET media_id = 999020 WHERE id = ?",
                (ids["orphan_action_mid"],),
            )
            raw_conn.execute(
                "UPDATE media_actions SET asset_id = 999021 WHERE id = ?",
                (ids["orphan_action_aid"],),
            )
            raw_conn.execute(
                "UPDATE llm_traces SET chat_id = 999777 WHERE id = ?",
                (ids["trace_deleted_chat"],),
            )
            raw_conn.commit()

        stats = await run_privacy_upgrade_sweep_for_profile(profile_id)
        assert stats.skipped is False
        assert stats.workspace_migrations_scrubbed >= 1
        assert stats.workspace_docs_purged >= 1
        assert stats.orphan_chat_drafts_removed == 2
        assert stats.workspace_blobs_removed >= 1
        assert stats.generation_jobs_removed >= 5
        assert stats.generation_jobs_scrubbed >= 2
        assert stats.chain_runs_removed >= 1
        assert stats.chain_runs_scrubbed >= 1
        assert stats.media_actions_removed >= 3
        assert stats.tool_states_scrubbed >= 1
        assert stats.llm_traces_removed >= 3

        # Verify workspace_blobs disk state
        assert (blob_dir / live_blob_digest).exists()
        assert not (blob_dir / orphan_blob_digest).exists()

        async with db_session() as session:
            # 1. workspace_migrations payload stripped, metadata preserved
            mig_row = await session.get(WorkspaceMigration, ids["mig"])
            assert mig_row is not None
            assert mig_row.applied is True
            mig_payload = json.loads(mig_row.payload)
            assert mig_payload == {"meta": {"kind": "electron"}, "doc_count": 1}
            assert "deleted secret" not in mig_row.payload
            assert json.loads(mig_row.stats)["dropped"] == []

            # 2. workspace_docs
            remaining_docs = {
                (d.namespace, d.key) for d in await session.scalars(select(WorkspaceDoc))
            }
            assert (workspace_service.TAB, "tool:flux:i:expired") not in remaining_docs
            assert (workspace_service.TAB, "tool:flux:i:fresh") in remaining_docs
            assert (workspace_service.KV, "chat_999111_draft") not in remaining_docs
            assert (workspace_service.KV, "chat_999111_draft_attachments") not in remaining_docs
            assert (workspace_service.KV, f"chat_{ids['live_chat']}_draft") in remaining_docs

            # 3. generation_jobs
            assert await session.get(GenerationJob, ids["orphan_single_job"]) is None
            assert await session.get(GenerationJob, ids["orphan_multi_job"]) is None
            assert await session.get(GenerationJob, ids["standalone_failed_job"]) is None
            assert await session.get(GenerationJob, ids["standalone_cancelled_job"]) is None
            assert await session.get(GenerationJob, ids["batch_all_failed"]) is None

            kept_multi = await session.get(GenerationJob, ids["surviving_multi_job"])
            assert kept_multi is not None
            assert kept_multi.result_media_id == ids["live_media"]
            assert json.loads(kept_multi.result_media_ids) == [ids["live_media"]]
            kept_params = json.loads(kept_multi.parameters)
            assert kept_params["source_media_id"] is None
            assert kept_params["input_media_ids"] == [ids["live_media"]]
            assert kept_params["deleted_ref"] is None

            assert await session.get(GenerationJob, ids["trashed_job"]) is not None
            assert await session.get(GenerationJob, ids["active_job"]) is not None
            assert await session.get(GenerationJob, ids["batch_live_job"]) is not None

            scrubbed_sibling = await session.get(GenerationJob, ids["batch_failed_sibling"])
            assert scrubbed_sibling is not None
            assert "sibling secret prompt" not in (scrubbed_sibling.parameters or "")

            # 4. postprocessing_chain_runs
            assert await session.get(PostProcessingChainRun, ids["orphan_run"]) is None
            assert await session.get(PostProcessingChainRun, ids["trashed_run"]) is not None
            kept_run = await session.get(PostProcessingChainRun, ids["partial_run"])
            assert kept_run is not None
            assert kept_run.final_media_id is None
            assert kept_run.last_good_media_id == ids["live_media"]
            steps = json.loads(kept_run.step_results)
            assert steps[0]["media_id"] == ids["live_media"]
            assert steps[1].get("deleted") is True and "media_id" not in steps[1]

            # 5. media_actions
            assert await session.get(MediaAction, ids["orphan_action_mid"]) is None
            assert await session.get(MediaAction, ids["orphan_action_aid"]) is None
            assert await session.get(MediaAction, ids["orphan_action_detail"]) is None
            assert await session.get(MediaAction, ids["live_action"]) is not None
            assert await session.get(MediaAction, ids["trashed_action"]) is not None

            # 6. ToolState
            ts_row = await session.scalar(
                select(ToolState).where(ToolState.full_tool_id == "comfyui:edit_p3")
            )
            assert ts_row is not None
            ts_data = json.loads(ts_row.state)
            assert [item["media_id"] for item in ts_data["inputImages"]] == [
                ids["live_media"],
                ids["trashed_media"],
            ]
            assert ts_data["remixSource"] is None
            assert ts_data["maskDataUrl"] is None

            # 7. LLMTrace
            assert await session.get(LLMTrace, ids["trace_deleted_chat"]) is None
            assert await session.get(LLMTrace, ids["trace_cleared_chat"]) is None
            assert await session.get(LLMTrace, ids["trace_orphan_tc"]) is None
            assert await session.get(LLMTrace, ids["trace_live"]) is not None

    @pytest.mark.asyncio
    async def test_flow_runtime_scrub_and_vacuum_reclaims_deleted_bytes(
        self, client, db_session, tmp_path: Path
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_file = tmp_path / "flow_live.png"
        _create_dummy_file(live_file, b"flow-live")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            live_flow = Flow(
                name="Live Flow",
                execution_state="paused",
            )
            session.add(live_flow)
            await session.commit()
            live_media_id = live_media.id
            live_flow_id = live_flow.id

        flows_root = get_flows_root(profile_id)
        live_flow_dir = flows_root / str(live_flow_id)
        orphan_flow_dir = flows_root / "887766"
        legacy_orphan_flow = app_dirs.get_data_dir() / "flows" / "887755"
        legacy_eq_store = app_dirs.get_data_dir() / "equation_store" / "equations.db"
        _create_dummy_file(orphan_flow_dir / "state.db", b"orphan-flow")
        _create_dummy_file(legacy_orphan_flow / "state.db", b"legacy-orphan-flow")
        _create_dummy_file(legacy_eq_store, b"legacy-eq-store")

        # Populate live flow state.db with deleted & live media refs + sentinel string
        state_db_path = live_flow_dir / "state.db"
        create_flow_state_db(state_db_path)
        flow_sentinel = "FLOW_DELETED_SENTINEL_994411_SECRET"
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(str(state_db_path))
        conn.execute("PRAGMA secure_delete = OFF")
        conn.execute(
            "INSERT INTO equations (equation_key, equation_type, definition, status, result, result_media_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "eq:deleted",
                "generate",
                json.dumps({"media_id": 994411, "note": flow_sentinel}),
                "computed",
                json.dumps({"media_id": 994411, "prompt": flow_sentinel}),
                json.dumps([994411]),
                now_iso,
            ),
        )
        eq_id = conn.execute("SELECT id FROM equations WHERE equation_key = 'eq:deleted'").fetchone()[0]
        conn.execute(
            "INSERT INTO equations (equation_key, equation_type, definition, status, result, result_media_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "eq:live",
                "generate",
                json.dumps({"media_id": live_media_id}),
                "computed",
                json.dumps({"media_id": live_media_id, "prompt": "KEEP_FLOW_LIVE"}),
                json.dumps([live_media_id]),
                now_iso,
            ),
        )
        conn.execute(
            "INSERT INTO tasks (equation_id, task_type, status, payload, resolution, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                eq_id,
                "choose",
                "resolved",
                json.dumps({"items": [{"media_id": 994411, "label": flow_sentinel}]}),
                json.dumps({"selected": {"media_id": 994411, "label": flow_sentinel}}),
                now_iso,
            ),
        )
        conn.execute(
            "INSERT INTO hitl_results (equation_key, inputs_hash, resolution, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                "eq:deleted",
                "hash1",
                json.dumps({"media_id": 994411, "label": flow_sentinel}),
                now_iso,
            ),
        )
        conn.commit()
        conn.close()

        # Populate per-profile equation_store with deleted & live entries + orphan blob
        eq_store_dir = get_equation_store_dir(profile_id)
        with ProfileScope(profile_id):
            store = EquationStore(eq_store_dir)
            eq_sentinel = "EQ_STORE_DELETED_SENTINEL_883322"
            store.insert(
                "sk-deleted",
                "generate",
                result_small={"media_id": 994411, "prompt": eq_sentinel},
                result_media_ids=[994411],
            )
            store.insert(
                "sk-live",
                "generate",
                result_small={"media_id": live_media_id, "prompt": "KEEP_EQ_LIVE"},
                result_media_ids=[live_media_id],
            )
        orphan_eq_blob = eq_store_dir / "blobs" / "ff" / ("f" * 64)
        _create_dummy_file(orphan_eq_blob, b"orphan-eq-blob")

        report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
        p_stats = report["profiles"][profile_id]
        i_stats = report["install"]
        assert p_stats.orphan_flows_removed == 1
        assert p_stats.flow_records_scrubbed >= 4
        assert p_stats.flow_dbs_vacuumed == 2
        assert i_stats is not None
        assert i_stats.legacy_flows_removed == 1
        assert i_stats.legacy_equation_store_retired is True

        assert not orphan_flow_dir.exists()
        assert not legacy_orphan_flow.exists()
        assert not (app_dirs.get_data_dir() / "equation_store").exists()
        assert not orphan_eq_blob.exists()

        # Raw SQLite file bytes for both state.db and equations.db must no longer contain sentinels!
        assert flow_sentinel.encode() not in state_db_path.read_bytes()
        assert b"KEEP_FLOW_LIVE" in state_db_path.read_bytes()
        eq_db_bytes = (eq_store_dir / "equations.db").read_bytes()
        assert eq_sentinel.encode() not in eq_db_bytes
        assert b"KEEP_EQ_LIVE" in eq_db_bytes

        # Live equation & store entry remain intact
        with ProfileScope(profile_id):
            reopened = EquationStore(eq_store_dir)
            assert reopened.lookup("sk-deleted") is None
            live_entry = reopened.lookup("sk-live")
            assert live_entry is not None
            assert live_entry["result_small"] == {"media_id": live_media_id, "prompt": "KEEP_EQ_LIVE"}


class TestPhase3VacuumEpochIdempotencyAndCrashSafety:
    @pytest.mark.asyncio
    async def test_profile_db_vacuum_zeroes_freed_pages_bumps_epoch_and_is_idempotent(
        self, client, db_session
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        sentinel = "PRE_PHASE1_FREED_PAGE_SECRET_SENTINEL_77442211"
        db_path = Path(db.db_path)

        # Simulate a pre-Phase-1/2 deletion made with PRAGMA secure_delete = OFF so the
        # deleted text remains in SQLite's freelist pages on disk before upgrade sweep.
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.execute("PRAGMA secure_delete = OFF")
        raw_conn.execute(
            "INSERT INTO _meta (key, value) VALUES (?, ?)",
            ("temp_pre_upgrade_secret", sentinel * 20),
        )
        raw_conn.commit()
        raw_conn.execute("DELETE FROM _meta WHERE key = 'temp_pre_upgrade_secret'")
        raw_conn.commit()
        raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw_conn.close()

        assert sentinel.encode() in db_path.read_bytes(), (
            "precondition failed: sentinel should linger in freed SQLite page before VACUUM"
        )

        async with db_session() as session:
            epoch_before = await get_deletion_epoch(session)
            assert await is_profile_swept(session) is False
        assert is_install_swept() is False

        # First sweep runs VACUUM + bumps deletion_epoch + writes markers
        first = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
        p_first = first["profiles"][profile_id]
        i_first = first["install"]
        assert p_first.skipped is False
        assert p_first.profile_db_vacuumed is True
        assert p_first.deletion_epoch == epoch_before + 1
        assert i_first is not None and i_first.skipped is False

        # Freed page sentinel is completely gone from main DB and WAL on disk!
        assert sentinel.encode() not in db_path.read_bytes()
        wal_path = Path(f"{db_path}-wal")
        if wal_path.exists():
            assert sentinel.encode() not in wal_path.read_bytes()

        async with db_session() as session:
            assert await is_profile_swept(session) is True
            assert await get_deletion_epoch(session) == epoch_before + 1
        assert is_install_swept() is True

        # Second sweep is an immediate idempotent no-op: no extra epoch bump, new files untouched
        new_cache_file = app_dirs.get_cache_dir() / "reference-prep-cache" / "post_sweep_new.png"
        _create_dummy_file(new_cache_file, b"new-post-sweep-bytes")
        try:
            second = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert second["profiles"][profile_id].skipped is True
            assert second["install"] is not None and second["install"].skipped is True
            async with db_session() as session:
                assert await get_deletion_epoch(session) == epoch_before + 1
            assert new_cache_file.exists()
        finally:
            new_cache_file.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_crash_safety_marker_not_written_on_failure_and_retries_cleanly(
        self, client, db_session
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        async with db_session() as session:
            epoch_before = await get_deletion_epoch(session)

        # Simulate mid-sweep crash during profile DB VACUUM
        with patch(
            "privacy_upgrade_sweep._vacuum_profile_db",
            new=AsyncMock(side_effect=RuntimeError("simulated disk error")),
        ):
            report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert profile_id not in report["profiles"]

        # Profile marker must NOT be written and deletion_epoch must NOT have bumped
        async with db_session() as session:
            assert await is_profile_swept(session) is False
            assert await get_deletion_epoch(session) == epoch_before

        # Retry without error succeeds and writes the marker
        retry_stats = await run_privacy_upgrade_sweep_for_profile(profile_id)
        assert retry_stats.skipped is False
        assert retry_stats.profile_db_vacuumed is True
        assert retry_stats.deletion_epoch == epoch_before + 1
        async with db_session() as session:
            assert await is_profile_swept(session) is True

    @pytest.mark.asyncio
    async def test_install_sweep_fails_closed_when_profile_db_unreadable(
        self, client, db_session
    ):
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        legacy_ws = app_dirs.get_data_dir() / "chats" / "554433" / "workspace" / "wait.txt"
        _create_dummy_file(legacy_ws, b"wait-until-all-profiles-readable")
        try:
            # Passing a profile ID not in the registry causes fail-closed deferral
            stats = await run_install_privacy_upgrade_sweep(
                profile_ids=[profile_id, "missing_unregistered_profile"]
            )
            assert stats.skipped is False
            assert stats.legacy_workspaces_removed == 0
            assert is_install_swept() is False
            assert legacy_ws.exists()

            # Once only registered profiles are passed, sweep completes and removes orphan
            stats2 = await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert stats2.skipped is False
            assert stats2.legacy_workspaces_removed >= 1
            assert is_install_swept() is True
            assert not (app_dirs.get_data_dir() / "chats" / "554433").exists()
        finally:
            legacy_ws.unlink(missing_ok=True)


class TestPhase3SolReviewRegressions:
    @pytest.mark.asyncio
    async def test_soft_deleted_flow_in_trash_is_preserved_in_profile_and_legacy_sweeps(
        self, client, db_session, tmp_path: Path
    ):
        """S1: Soft-deleted (in-Trash) Flow rows still own their programs and state DBs."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        async with db_session() as session:
            trashed_flow = Flow(
                name="Trashed Flow",
                execution_state="paused",
                deleted_at=datetime.utcnow(),
            )
            session.add(trashed_flow)
            await session.commit()
            trashed_flow_id = trashed_flow.id

        profile_flow_dir = get_flows_root(profile_id) / str(trashed_flow_id)
        legacy_flow_dir = app_dirs.get_data_dir() / "flows" / str(trashed_flow_id)
        profile_program = profile_flow_dir / "program.py"
        _create_dummy_file(profile_program, b"def run(): return 1\n")
        create_flow_state_db(profile_flow_dir / "state.db")
        create_flow_state_db(legacy_flow_dir / "state.db")

        # Insert a deleted-media reference into the trashed flow's state.db; it should be
        # scrubbed in-place while the flow directory & program survive for restore.
        now_iso = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(str(profile_flow_dir / "state.db")) as conn:
            conn.execute(
                "INSERT INTO equations (equation_key, equation_type, definition, status, result, result_media_ids, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "eq:trashed-flow-deleted-media",
                    "generate",
                    json.dumps({"media_id": 995511}),
                    "computed",
                    json.dumps({"media_id": 995511, "prompt": "TRASHED_FLOW_DELETED_SENTINEL"}),
                    json.dumps([995511]),
                    now_iso,
                ),
            )
            conn.commit()

        try:
            report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert report["profiles"][profile_id].skipped is False
            assert report["install"] is not None and report["install"].skipped is False

            assert profile_flow_dir.is_dir()
            assert profile_program.exists()
            assert (profile_flow_dir / "state.db").is_file()
            assert legacy_flow_dir.is_dir()
            assert (legacy_flow_dir / "state.db").is_file()
            assert b"TRASHED_FLOW_DELETED_SENTINEL" not in (profile_flow_dir / "state.db").read_bytes()
        finally:
            if legacy_flow_dir.exists():
                import shutil

                shutil.rmtree(legacy_flow_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_custom_upload_directory_preserves_unrelated_files_and_deletes_stimma_orphans(
        self, client, db_session, tmp_path: Path
    ):
        """S2: Custom upload_directory requires Stimma filename evidence before unlinking."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        custom_upload_dir = tmp_path / "custom_shared_uploads"
        custom_upload_dir.mkdir(parents=True, exist_ok=True)

        unrelated_doc = custom_upload_dir / "personal_notes.txt"
        unrelated_photo = custom_upload_dir / "vacation.jpg"
        orphan_mask = custom_upload_dir / "mask_20250101_120000_deadbeef.png"
        orphan_paint = custom_upload_dir / "paint_layer_20250101_120000_cafebabe.png"
        orphan_ref = custom_upload_dir / "ref_20250101_120000_01234567.jpg"
        referenced_mask = custom_upload_dir / "mask_20250101_120000_11223344.png"

        for p in (
            unrelated_doc,
            unrelated_photo,
            orphan_mask,
            orphan_paint,
            orphan_ref,
            referenced_mask,
        ):
            _create_dummy_file(p, b"upload-bytes")

        async with db_session() as session:
            session.add(
                ToolState(
                    full_tool_id="comfyui:inpaint_custom_dir",
                    state=json.dumps({"maskPath": str(referenced_mask)}),
                )
            )
            await session.commit()

        settings = get_settings()
        with patch.object(
            type(settings), "get_upload_directory", return_value=str(custom_upload_dir)
        ):
            stats = await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert stats.orphan_uploads_removed == 3
            assert unrelated_doc.exists()
            assert unrelated_photo.exists()
            assert referenced_mask.exists()
            assert not orphan_mask.exists()
            assert not orphan_paint.exists()
            assert not orphan_ref.exists()

    @pytest.mark.asyncio
    async def test_shared_configured_folder_receipts_preserve_other_profiles_references(
        self, client, db_session, tmp_path: Path
    ):
        """S3: Per-profile sweep must not prune another profile's receipts in a shared folder."""
        profile_id, profile_cfg, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        shared_folder = tmp_path / "shared_library_folder"
        shared_folder.mkdir(parents=True, exist_ok=True)
        p2_receipt = shared_folder / ".stp-receipts" / "profile2_live_key" / "out.png"
        orphan_receipt = shared_folder / ".stp-receipts" / "orphan_shared_key" / "gone.png"
        _create_dummy_file(p2_receipt, b"p2-receipt")
        _create_dummy_file(orphan_receipt, b"orphan-receipt")

        second_profile_id = "other_profile_s3"
        second_db_path = tmp_path / "other_profile_s3.db"
        second_db = Database(db_path=str(second_db_path))
        async with second_db.async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await second_db.init_db()
        p2_media_file = shared_folder / "p2_live.png"
        _create_dummy_file(p2_media_file, b"p2-media")
        async with second_db.async_session_maker() as s2:
            m2 = await create_media_item(s2, file_path=str(p2_media_file))
            s2.add(
                ManagedArtifact(
                    artifact_kind="generation_receipt_file",
                    owner_kind="media_item",
                    owner_id=str(m2.id),
                    media_id=m2.id,
                    locator=str(p2_receipt),
                    state="available",
                )
            )
            await s2.commit()

        settings = get_settings()
        registry = get_database_registry()
        second_profile_cfg = ProfileConfig(
            id=second_profile_id,
            name="Other Profile S3",
            database=str(second_db_path),
            folders=[FolderConfig(path=str(shared_folder))],
        )
        orig_folders = list(profile_cfg.folders or [])
        profile_cfg.folders = [*orig_folders, FolderConfig(path=str(shared_folder))]
        settings.profiles.append(second_profile_cfg)
        registry.register_profile(second_profile_cfg)
        registry._databases[second_profile_id] = second_db

        try:
            # Running profile 1's sweep alone must NOT delete profile 2's receipt.
            await run_privacy_upgrade_sweep_for_profile(profile_id)
            assert p2_receipt.exists()

            # Install-level sweep collects references across BOTH profiles, preserving
            # profile 2's receipt while removing the genuinely orphaned receipt.
            install_stats = await run_install_privacy_upgrade_sweep(
                profile_ids=[profile_id, second_profile_id]
            )
            assert install_stats.orphan_receipts_removed >= 1
            assert p2_receipt.exists()
            assert not orphan_receipt.exists()
        finally:
            profile_cfg.folders = orig_folders
            settings.profiles = [p for p in settings.profiles if p.id != second_profile_id]
            await registry.unregister_profile(second_profile_id)

    @pytest.mark.asyncio
    async def test_queued_job_prepared_cache_inputs_preserved_during_cache_purge(
        self, client, db_session, tmp_path: Path
    ):
        """S4: Untracked cache purge must preserve inputs referenced by queued jobs."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        cache_dir = app_dirs.get_cache_dir()
        queued_ref = cache_dir / "reference-prep-cache" / "queued_input.png"
        stale_ref = cache_dir / "reference-prep-cache" / "stale_input.png"
        queued_cn = cache_dir / "controlnet-cache" / "queued_depth.png"
        stale_cn = cache_dir / "controlnet-cache" / "stale_depth.png"
        for p in (queued_ref, stale_ref, queued_cn, stale_cn):
            _create_dummy_file(p, b"cache-input-bytes")

        async with db_session() as session:
            queued_job = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="queued",
                parameters=json.dumps({
                    "input_images": [str(queued_ref)],
                    "controlnet_image": str(queued_cn),
                }),
            )
            session.add(queued_job)
            await session.commit()

        stats = await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
        assert stats.skipped is False
        assert queued_ref.exists()
        assert queued_cn.exists()
        assert not stale_ref.exists()
        assert not stale_cn.exists()

    @pytest.mark.asyncio
    async def test_strict_failure_propagation_aborts_without_writing_markers(
        self, client, db_session, tmp_path: Path
    ):
        """S5: Unlink, WAL busy checkpoint, and install cleanup errors must not write markers."""
        from privacy_upgrade_sweep import _assert_wal_checkpoint_not_busy

        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        # 1. WAL checkpoint busy result must raise.
        with pytest.raises(RuntimeError, match="busy"):
            _assert_wal_checkpoint_not_busy((1, 4, 2))
        _assert_wal_checkpoint_not_busy((0, 4, 4))

        # 2. Failed directory removal in profile sweep must abort before writing profile marker.
        orphan_stack = app_dirs.get_profile_dir(profile_id) / "image_stacks" / "776655" / "manifest.json"
        _create_dummy_file(orphan_stack, b"{}")
        with patch("privacy_upgrade_sweep.shutil.rmtree", side_effect=PermissionError("locked")):
            with pytest.raises(PermissionError):
                await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            assert await is_profile_swept(session) is False

        # 3. Failed unlink in install sweep must abort before writing install marker.
        stray_jpeg = app_dirs.get_cache_dir() / "locked_vision.jpg"
        _create_dummy_file(stray_jpeg, b"jpeg")
        try:
            with patch("pathlib.Path.unlink", side_effect=PermissionError("cannot unlink")):
                with pytest.raises(PermissionError):
                    await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert is_install_swept() is False
        finally:
            stray_jpeg.unlink(missing_ok=True)

        # 4. Subsequent clean run succeeds and writes both markers.
        report = await run_privacy_upgrade_sweep(profile_ids=[profile_id])
        assert report["profiles"][profile_id].skipped is False
        assert report["install"] is not None and report["install"].skipped is False
        assert not orphan_stack.parent.exists()
        async with db_session() as session:
            assert await is_profile_swept(session) is True
        assert is_install_swept() is True

    @pytest.mark.asyncio
    async def test_delegate_llm_trace_with_parent_item_id_is_preserved(
        self, client, db_session
    ):
        """S7: Delegate traces store str(parent_item_id) in tool_call_id and must survive."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        async with db_session() as session:
            chat = Chat(name="Delegate Trace Chat")
            session.add(chat)
            await session.flush()

            parent_item = ChatItem(
                chat_id=chat.id,
                item_type="assistant",
                tool_call_id=None,
            )
            session.add(parent_item)
            await session.flush()

            delegate_trace = LLMTrace(
                chat_id=chat.id,
                tool_call_id=str(parent_item.id),
                trace_type="delegate",
                messages="[]",
                model="gpt",
            )
            orphan_delegate_trace = LLMTrace(
                chat_id=chat.id,
                tool_call_id="999888777",
                trace_type="delegate",
                messages="[]",
                model="gpt",
            )
            session.add_all([delegate_trace, orphan_delegate_trace])
            await session.commit()
            delegate_trace_id = delegate_trace.id
            orphan_trace_id = orphan_delegate_trace.id

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            assert await session.get(LLMTrace, delegate_trace_id) is not None
            assert await session.get(LLMTrace, orphan_trace_id) is None

    @pytest.mark.asyncio
    async def test_active_batch_preserves_anchor_job_and_batch_total_when_first_output_deleted(
        self, client, db_session, tmp_path: Path
    ):
        """S8: Preserve batch anchor job (batch_total) while any sibling in the batch is active."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_file = tmp_path / "batch_s8.png"
        _create_dummy_file(live_file, b"batch-s8")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            anchor_job = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                batch_id="batch-active-s8",
                batch_total=2,
                result_media_id=live_media.id,
                parameters=json.dumps({"prompt": "secret deleted batch anchor prompt"}),
            )
            queued_sibling = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="queued",
                batch_id="batch-active-s8",
                batch_total=2,
                parameters=json.dumps({"prompt": "still queued sibling"}),
            )
            session.add_all([anchor_job, queued_sibling])
            await session.commit()
            anchor_id = anchor_job.id
            sibling_id = queued_sibling.id

        # Simulate pre-upgrade deletion of anchor job's output media
        with sqlite3.connect(str(db.db_path)) as raw_conn:
            raw_conn.execute("PRAGMA foreign_keys = OFF")
            raw_conn.execute(
                "UPDATE generation_jobs SET result_media_id = 999555 WHERE id = ?",
                (anchor_id,),
            )
            raw_conn.commit()

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            kept_anchor = await session.get(GenerationJob, anchor_id)
            assert kept_anchor is not None
            assert kept_anchor.batch_total == 2
            assert kept_anchor.result_media_id is None
            assert "secret deleted batch anchor prompt" not in (kept_anchor.parameters or "")
            assert await session.get(GenerationJob, sibling_id) is not None

    @pytest.mark.asyncio
    async def test_job_parameter_scrub_covers_video_audio_and_aligns_positional_arrays(
        self, client, db_session, tmp_path: Path
    ):
        """S9: Scrub input_video/audio_media_ids and keep positional image arrays aligned."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_img = tmp_path / "live_s9.png"
        live_vid = tmp_path / "live_s9.mp4"
        _create_dummy_file(live_img, b"img")
        _create_dummy_file(live_vid, b"vid")
        deleted_img = str(app_dirs.get_profile_dir(profile_id) / "deleted_s9.png")
        deleted_vid = str(app_dirs.get_profile_dir(profile_id) / "deleted_s9.mp4")
        deleted_aud = str(app_dirs.get_profile_dir(profile_id) / "deleted_s9.mp3")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_img))
            live_video = await create_media_item(session, file_path=str(live_vid))
            job = GenerationJob(
                tool_id="comfyui:multimodal",
                generator_type="comfyui",
                generator_name="local",
                model_name="wan",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=live_media.id,
                parameters=json.dumps({
                    "input_media_ids": [999111, live_media.id],
                    "input_images": [deleted_img, str(live_img)],
                    "_original_input_paths": [deleted_img, str(live_img)],
                    "_input_preprocessors": [{"type": "canny"}, {"type": "depth"}],
                    "input_video_media_ids": [999222, live_video.id],
                    "input_videos": [deleted_vid, str(live_vid)],
                    "input_audio_media_ids": [999333],
                    "input_audios": [deleted_aud],
                }),
            )
            session.add(job)
            await session.commit()
            job_id = job.id
            live_media_id = live_media.id
            live_video_id = live_video.id

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            refreshed = await session.get(GenerationJob, job_id)
            assert refreshed is not None
            params = json.loads(refreshed.parameters)
            assert params["input_media_ids"] == [live_media_id]
            assert params["input_images"] == [str(live_img)]
            assert params["_original_input_paths"] == [str(live_img)]
            assert params["_input_preprocessors"] == [{"type": "depth"}]
            assert params["input_video_media_ids"] == [live_video_id]
            assert params["input_videos"] == [str(live_vid)]
            assert params["input_audio_media_ids"] == []
            assert params["input_audios"] == []

    @pytest.mark.asyncio
    async def test_stale_drag_snapshot_and_orphan_thumbnail_cache_rows_are_pruned(
        self, client, db_session, tmp_path: Path
    ):
        """S10: Prune expired drag_snapshots and orphan MediaThumbnailCache entries."""
        import drag_snapshots

        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_file = tmp_path / "drag_s10.png"
        _create_dummy_file(live_file, b"drag-live")

        snap_root = drag_snapshots.snapshot_root()
        expired_snap_path = snap_root / "expired_dir_s10" / "snapshot.png"  # intentionally absent on disk
        live_snap_path = snap_root / "live_dir_s10" / "snapshot.png"
        orphan_snap_path = snap_root / "orphan_dir_s10" / "snapshot.png"
        _create_dummy_file(live_snap_path, b"live-snap")
        _create_dummy_file(orphan_snap_path, b"orphan-snap")

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            session.add_all([
                MediaThumbnailCache(media_id=live_media.id, cache_path=str(expired_snap_path)),
                MediaThumbnailCache(media_id=live_media.id, cache_path=str(live_snap_path)),
                MediaThumbnailCache(media_id=live_media.id, cache_path=str(orphan_snap_path)),
            ])
            await session.commit()
            live_media_id = live_media.id

        # Patch the third row to belong to a deleted media_id (PortableProfilePath stores tokenized path)
        with sqlite3.connect(str(db.db_path)) as raw_conn:
            raw_conn.execute("PRAGMA foreign_keys = OFF")
            cur = raw_conn.execute(
                "UPDATE media_thumbnail_cache SET media_id = 999444 WHERE cache_path LIKE '%orphan_dir_s10%'",
            )
            assert cur.rowcount == 1
            raw_conn.commit()

        try:
            stats = await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])
            assert stats.stale_thumbnail_cache_rows_removed >= 2

            async with db_session() as session:
                assert (
                    await session.get(MediaThumbnailCache, (live_media_id, str(expired_snap_path)))
                    is None
                )
                assert (
                    await session.get(MediaThumbnailCache, (live_media_id, str(live_snap_path)))
                    is not None
                )
                assert (
                    await session.get(MediaThumbnailCache, (999444, str(orphan_snap_path)))
                    is None
                )
            assert live_snap_path.exists()
            assert not orphan_snap_path.exists()
            assert not orphan_snap_path.parent.exists()
        finally:
            if live_snap_path.parent.exists():
                import shutil

                shutil.rmtree(live_snap_path.parent, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_partial_receipt_metadata_error_blocks_marker_and_retries_after_payload_unlinked(
        self, client, db_session, tmp_path: Path, monkeypatch
    ):
        """S5: Partial receipt scrub must propagate metadata I/O failures and still clean metadata on retry."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        receipts_parent = app_dirs.get_data_dir() / "s5_receipt_retry_root"
        receipt_dir = receipts_parent / ".stp-receipts" / "job_s5_partial"
        live_payload = receipt_dir / "keep.png"
        orphan_payload = receipt_dir / "orphan.png"
        _create_dummy_file(live_payload, b"live-receipt-bytes")
        _create_dummy_file(orphan_payload, b"orphan-receipt-bytes")

        hashes_path = receipt_dir / "hashes.json"
        hashes_path.write_text(
            json.dumps(
                {
                    "keep.png": {"asset_id": "asset-keep.png", "sha256": "hash-keep"},
                    "orphan.png": {"asset_id": "asset-orphan.png", "sha256": "hash-orphan"},
                }
            ),
            encoding="utf-8",
        )
        result_path = receipt_dir / "result.json"
        result_path.write_text(
            json.dumps(
                {
                    "result": {
                        "output": {
                            "assets": [
                                {"asset_id": "asset-keep.png", "type": "image", "role": "primary"},
                                {"asset_id": "asset-orphan.png", "type": "image", "role": "primary"},
                            ]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        live_file = tmp_path / "s5_live.png"
        _create_dummy_file(live_file, b"live-media")
        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            session.add(
                ManagedArtifact(
                    artifact_kind="generation_receipt_file",
                    owner_kind="media_item",
                    owner_id=str(live_media.id),
                    media_id=live_media.id,
                    locator=str(live_payload),
                    state="available",
                )
            )
            await session.commit()

        from config import get_settings

        settings = get_settings()
        monkeypatch.setattr(type(settings), "get_upload_directory", lambda self: receipts_parent)

        real_read_text = Path.read_text
        fail_target: dict[str, Path | None] = {"path": hashes_path}

        def flaky_read_text(path_self: Path, *args, **kwargs):
            if fail_target["path"] is not None and path_self == fail_target["path"]:
                raise PermissionError(f"simulated {path_self.name} read failure")
            return real_read_text(path_self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)

        try:
            # Attempt 1: payload unlinked, hashes.json read fails -> marker must NOT be written.
            with pytest.raises(PermissionError, match="hashes.json"):
                await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

            assert not orphan_payload.exists()
            assert live_payload.exists()
            assert not is_install_swept()

            # Attempt 2: result.json read fails -> hashes.json stays intact and marker is STILL not written.
            fail_target["path"] = result_path
            with pytest.raises(PermissionError, match="result.json"):
                await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

            assert not is_install_swept()
            assert "orphan.png" in json.loads(hashes_path.read_text(encoding="utf-8"))

            # Attempt 3: payload is already gone, yet both result.json and hashes.json are reconciled cleanly.
            fail_target["path"] = None
            await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

            assert is_install_swept()
            assert live_payload.exists()
            assert json.loads(hashes_path.read_text(encoding="utf-8")) == {
                "keep.png": {"asset_id": "asset-keep.png", "sha256": "hash-keep"}
            }
            assert json.loads(result_path.read_text(encoding="utf-8")) == {
                "result": {
                    "output": {
                        "assets": [
                            {"asset_id": "asset-keep.png", "type": "image", "role": "primary"},
                        ]
                    }
                }
            }
        finally:
            import shutil

            if receipts_parent.exists():
                shutil.rmtree(receipts_parent, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_compact_audio_ids_preserve_live_unindexed_audio_and_align_all_image_companions(
        self, client, db_session, tmp_path: Path
    ):
        """S9: Compact audio IDs must not drop live unindexed paths; all positional image companions align."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_img = tmp_path / "live_s9_full.png"
        live_unindexed_audio = tmp_path / "live_unindexed_s9.mp3"
        _create_dummy_file(live_img, b"img-full")
        _create_dummy_file(live_unindexed_audio, b"audio-live-unindexed")

        deleted_img = str(app_dirs.get_profile_dir(profile_id) / "deleted_s9_full.png")
        deleted_audio = str(tmp_path / "deleted_missing_s9.mp3")  # missing on disk
        deleted_paint = str(app_dirs.get_profile_dir(profile_id) / "deleted_paint_s9.png")
        live_paint = str(live_img)

        async with db_session() as session:
            live_media = await create_media_item(
                session, file_path=str(live_img), file_hash="hash-live-s9"
            )
            job = GenerationJob(
                tool_id="comfyui:multimodal",
                generator_type="comfyui",
                generator_name="local",
                model_name="wan",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=live_media.id,
                parameters=json.dumps({
                    "input_media_ids": [999111, live_media.id],
                    "input_images": [deleted_img, str(live_img)],
                    "_original_input_paths": [deleted_img, str(live_img)],
                    "_original_input_hashes": ["hash-deleted-s9", "hash-live-s9"],
                    "_input_preprocessors": ["canny", "depth"],
                    "_input_preprocessor_params": [{"low": 10}, {"strength": 0.8}],
                    "_input_paint_layers": [deleted_paint, live_paint],
                    "_input_extend_padding": [{"top": 16}, {"bottom": 32}],
                    "_input_extend_bg_colors": ["#000000", "#ffffff"],
                    "_input_scales": [0.5, 1.25],
                    "_input_flips": [{"h": True}, {"v": True}],
                    "_input_crops": [{"x": 0, "y": 0}, {"x": 10, "y": 20}],
                    # Compact audio IDs: slot 0 is a live unindexed audio file, slot 1 was media 999333
                    "input_audio_media_ids": [999333],
                    "input_audios": [str(live_unindexed_audio), deleted_audio],
                }),
            )
            session.add(job)
            await session.commit()
            job_id = job.id
            live_media_id = live_media.id

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            refreshed = await session.get(GenerationJob, job_id)
            assert refreshed is not None
            params = json.loads(refreshed.parameters)
            assert params["input_media_ids"] == [live_media_id]
            assert params["input_images"] == [str(live_img)]
            assert params["_original_input_paths"] == [str(live_img)]
            assert params["_original_input_hashes"] == ["hash-live-s9"]
            assert params["_input_preprocessors"] == ["depth"]
            assert params["_input_preprocessor_params"] == [{"strength": 0.8}]
            assert params["_input_paint_layers"] == [live_paint]
            assert params["_input_extend_padding"] == [{"bottom": 32}]
            assert params["_input_extend_bg_colors"] == ["#ffffff"]
            assert params["_input_scales"] == [1.25]
            assert params["_input_flips"] == [{"v": True}]
            assert params["_input_crops"] == [{"x": 10, "y": 20}]
            assert params["input_audio_media_ids"] == []
            assert params["input_audios"] == [str(live_unindexed_audio)]

    @pytest.mark.asyncio
    async def test_unsettled_batch_preserves_failed_sibling_params_while_settled_batch_scrubs_them(
        self, client, db_session, tmp_path: Path
    ):
        """S13: Failed siblings in an active/unsettled batch remain retryable; settled ones are scrubbed."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        async with db_session() as session:
            # Unsettled batch (1 queued + 1 failed) -> failed sibling must keep retryable params.
            active_sibling = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="queued",
                batch_id="batch-unsettled-s13",
                batch_total=2,
                parameters=json.dumps({"prompt": "queued sibling prompt"}),
            )
            retryable_failed = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="failed",
                batch_id="batch-unsettled-s13",
                batch_total=2,
                error="transient timeout",
                parameters=json.dumps({"prompt": "retryable unsettled prompt", "seed": 42}),
            )
            # Settled batch (1 completed with live media + 1 failed, batch_total=2) -> failed sibling scrubbed.
            live_file = tmp_path / "settled_s13.png"
            _create_dummy_file(live_file, b"settled-s13")
            live_media = await create_media_item(session, file_path=str(live_file))
            settled_ok = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                batch_id="batch-settled-s13",
                batch_total=2,
                result_media_id=live_media.id,
                parameters=json.dumps({"prompt": "completed live prompt"}),
            )
            settled_failed = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="failed",
                batch_id="batch-settled-s13",
                batch_total=2,
                error="oom",
                parameters=json.dumps({"prompt": "SECRET_SETTLED_FAILED_PROMPT_S13"}),
            )
            session.add_all([active_sibling, retryable_failed, settled_ok, settled_failed])
            await session.commit()
            retryable_id = retryable_failed.id
            settled_failed_id = settled_failed.id

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            kept_retryable = await session.get(GenerationJob, retryable_id)
            assert kept_retryable is not None
            retryable_params = json.loads(kept_retryable.parameters)
            assert retryable_params.get("_scrubbed") is not True
            assert retryable_params["prompt"] == "retryable unsettled prompt"
            assert retryable_params["seed"] == 42

            scrubbed_settled = await session.get(GenerationJob, settled_failed_id)
            assert scrubbed_settled is not None
            settled_params = json.loads(scrubbed_settled.parameters)
            assert settled_params.get("_scrubbed") is True
            assert "SECRET_SETTLED_FAILED_PROMPT_S13" not in (scrubbed_settled.parameters or "")

    @pytest.mark.asyncio
    async def test_install_sweep_thumbnail_pruning_scrubs_main_db_and_retries_busy_checkpoint(
        self, client, db_session, tmp_path: Path, monkeypatch
    ):
        """S14: Thumbnail deletions must be flushed/truncated from main DB & WAL before install marker, including on retry."""
        import privacy_upgrade_sweep as sweep_mod

        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_file = tmp_path / "thumb_s14.png"
        _create_dummy_file(live_file, b"thumb-s14")
        sentinel = "SENTINEL_THUMB_S14_MUST_VANISH_FROM_MAIN_DB"
        missing_thumb_path = app_dirs.get_cache_dir() / "thumbnails" / f"{sentinel}.webp"

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            session.add(
                MediaThumbnailCache(media_id=live_media.id, cache_path=str(missing_thumb_path))
            )
            await session.commit()

        # Force the sentinel into the main DB file (not only WAL) before the install sweep runs.
        with sqlite3.connect(str(db.db_path)) as raw_conn:
            raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert sentinel.encode("utf-8") in Path(db.db_path).read_bytes()

        # Simulate a busy checkpoint right after Step 4 commits the thumbnail deletion.
        real_vacuum = sweep_mod._vacuum_profile_db
        real_checkpoint = sweep_mod._checkpoint_profile_db
        checkpoint_retry_calls = 0

        async def busy_first_vacuum(target_db):
            raise RuntimeError("WAL checkpoint busy (busy=1, log=2, checkpointed=0)")

        async def spy_checkpoint(target_db):
            nonlocal checkpoint_retry_calls
            checkpoint_retry_calls += 1
            return await real_checkpoint(target_db)

        monkeypatch.setattr(sweep_mod, "_vacuum_profile_db", busy_first_vacuum)
        monkeypatch.setattr(sweep_mod, "_checkpoint_profile_db", spy_checkpoint)

        with pytest.raises(RuntimeError, match="WAL checkpoint busy"):
            await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

        # Marker must NOT be written while pre-delete pages can still sit in the main DB.
        assert not is_install_swept()

        # Retry: stale_thumbs is now empty, so Step 4 must still run _checkpoint_profile_db
        # to flush the secure-deleted pages into the main DB and truncate the WAL.
        monkeypatch.setattr(sweep_mod, "_vacuum_profile_db", real_vacuum)
        await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

        assert is_install_swept()
        assert checkpoint_retry_calls >= 1

        sentinel_bytes = sentinel.encode("utf-8")
        assert sentinel_bytes not in Path(db.db_path).read_bytes()
        wal_path = Path(f"{db.db_path}-wal")
        if wal_path.exists():
            assert sentinel_bytes not in wal_path.read_bytes()

    @pytest.mark.asyncio
    async def test_partial_receipt_keeps_hashes_until_result_reconciled_when_unindexed_payload_survives(
        self, client, db_session, tmp_path: Path, monkeypatch
    ):
        """S5 (R3): Keep hashes.json intact until result.json succeeds even when its last indexed entry is removed."""
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        receipts_parent = app_dirs.get_data_dir() / "s5_unindexed_survivor_root"
        receipt_dir = receipts_parent / ".stp-receipts" / "job_s5_unindexed"
        protected_unindexed = receipt_dir / "unindexed_keep.png"
        orphan_indexed = receipt_dir / "orphan_indexed.png"
        _create_dummy_file(protected_unindexed, b"keep-unindexed")
        _create_dummy_file(orphan_indexed, b"orphan-indexed")

        hashes_path = receipt_dir / "hashes.json"
        hashes_path.write_text(
            json.dumps({"orphan_indexed.png": {"asset_id": "asset-orphan.png", "sha256": "h-orphan"}}),
            encoding="utf-8",
        )
        result_path = receipt_dir / "result.json"
        result_path.write_text(
            json.dumps(
                {
                    "result": {
                        "output": {
                            "assets": [
                                {"asset_id": "asset-orphan.png", "type": "image", "role": "primary"},
                            ]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        live_file = tmp_path / "s5_unindexed_live.png"
        _create_dummy_file(live_file, b"live-media")
        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))
            session.add(
                ManagedArtifact(
                    artifact_kind="generation_receipt_file",
                    owner_kind="media_item",
                    owner_id=str(live_media.id),
                    media_id=live_media.id,
                    locator=str(protected_unindexed),
                    state="available",
                )
            )
            await session.commit()

        from config import get_settings

        settings = get_settings()
        monkeypatch.setattr(type(settings), "get_upload_directory", lambda self: receipts_parent)

        real_read_text = Path.read_text
        fail_result = True

        def flaky_read_text(path_self: Path, *args, **kwargs):
            if fail_result and path_self == result_path:
                raise PermissionError("simulated result.json read failure")
            return real_read_text(path_self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)

        try:
            # Attempt 1: orphan_indexed is unlinked, result.json fails. hashes.json MUST stay on disk!
            with pytest.raises(PermissionError, match="result.json"):
                await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

            assert not orphan_indexed.exists()
            assert protected_unindexed.exists()
            assert hashes_path.exists()
            assert result_path.exists()
            assert not is_install_swept()

            # Attempt 2: result.json now succeeds -> stale result.json AND hashes.json are both removed.
            fail_result = False
            await run_install_privacy_upgrade_sweep(profile_ids=[profile_id])

            assert is_install_swept()
            assert protected_unindexed.exists()
            assert not result_path.exists()
            assert not hashes_path.exists()
        finally:
            import shutil

            if receipts_parent.exists():
                shutil.rmtree(receipts_parent, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_s9_nulls_deleted_positional_id_on_live_path_and_reconciles_compact_hashes(
        self, client, db_session, tmp_path: Path
    ):
        """S9 (R3): Null deleted IDs in surviving positional slots; reconcile compact hashes including unindexed files."""
        import hashlib

        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        live_img_a = tmp_path / "live_s9_r3_a.png"
        live_img_b = tmp_path / "live_s9_r3_b.png"
        unindexed_img = tmp_path / "unindexed_s9_r3.png"
        _create_dummy_file(live_img_a, b"live-a-bytes")
        _create_dummy_file(live_img_b, b"live-b-bytes")
        _create_dummy_file(unindexed_img, b"unindexed-real-bytes")
        unindexed_sha256 = hashlib.sha256(b"unindexed-real-bytes").hexdigest()
        deleted_missing = str(tmp_path / "deleted_missing_s9_r3.png")

        async with db_session() as session:
            media_a = await create_media_item(
                session, file_path=str(live_img_a), file_hash="hash-live-a"
            )
            media_b = await create_media_item(
                session, file_path=str(live_img_b), file_hash="hash-live-b"
            )

            # Case 1: Positional deleted ID (999111) paired with a live path -> keep slot, null ID, drop stale hash.
            job_positional = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "input_media_ids": [999111, media_b.id],
                    "input_images": [str(live_img_a), str(live_img_b)],
                    "_original_input_paths": [str(live_img_a), str(live_img_b)],
                    "_original_input_hashes": ["hash-deleted-999111", "hash-live-b"],
                }),
            )

            # Case 2: Compact deleted ID removed WITHOUT dropping any path -> stale hash removed, live hash kept.
            job_compact_no_drop = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "input_media_ids": [999222],
                    "input_images": [str(live_img_a), str(unindexed_img)],
                    "_original_input_paths": [str(live_img_a), str(unindexed_img)],
                    "_original_input_hashes": ["hash-deleted-999222", "hash-live-a", unindexed_sha256],
                }),
            )

            # Case 3: Compact hashes when dropping a deleted path while an unindexed file survives -> keep unindexed hash!
            job_compact_drop = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "input_media_ids": [999333],
                    "input_images": [str(unindexed_img), deleted_missing, str(live_img_b)],
                    "_original_input_paths": [str(unindexed_img), deleted_missing, str(live_img_b)],
                    "_original_input_hashes": [unindexed_sha256, "hash-deleted-999333"],
                }),
            )

            session.add_all([job_positional, job_compact_no_drop, job_compact_drop])
            await session.commit()
            id_pos = job_positional.id
            id_no_drop = job_compact_no_drop.id
            id_drop = job_compact_drop.id
            media_b_id = media_b.id

        await run_privacy_upgrade_sweep_for_profile(profile_id)
        async with db_session() as session:
            p1 = json.loads((await session.get(GenerationJob, id_pos)).parameters)
            assert p1["input_media_ids"] == [None, media_b_id]
            assert p1["input_images"] == [str(live_img_a), str(live_img_b)]
            assert p1["_original_input_hashes"] == ["hash-live-b"]

            p2 = json.loads((await session.get(GenerationJob, id_no_drop)).parameters)
            assert p2["input_media_ids"] == []
            assert p2["input_images"] == [str(live_img_a), str(unindexed_img)]
            assert p2["_original_input_hashes"] == ["hash-live-a", unindexed_sha256]

            p3 = json.loads((await session.get(GenerationJob, id_drop)).parameters)
            assert p3["input_media_ids"] == []
            assert p3["input_images"] == [str(unindexed_img), str(live_img_b)]
            assert p3["_original_input_paths"] == [str(unindexed_img), str(live_img_b)]
            assert p3["_original_input_hashes"] == [unindexed_sha256]

    @pytest.mark.asyncio
    async def test_legacy_null_batch_total_respects_retention_window_and_full_sweep_protects_retryable_inputs(
        self, client, db_session, tmp_path: Path, monkeypatch
    ):
        """S13, S15 & S16: Startup purge(failed_ttl=0) still deletes standalone failed jobs,
        while legacy null batch_total uses FAILED_JOB_RETENTION so startup + full sweep
        preserve recent retryable sibling parameters, prepared inputs, and masks."""
        from datetime import datetime, timedelta

        from config import get_settings
        from generation_queue import FAILED_JOB_RETENTION, get_generation_queue

        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        cache_dir = app_dirs.get_cache_dir()
        uploads_dir = app_dirs.get_uploads_dir()

        # Unique prepared input under cache_dir and uploaded mask under uploads_dir referenced ONLY
        # by a failed sibling in an unsettled batch (plus unreferenced controls that should be removed).
        retryable_prepared = cache_dir / "reference-prep-cache" / "s15_retryable_prepared.png"
        orphan_prepared = cache_dir / "reference-prep-cache" / "s15_orphan_prepared.png"
        retryable_mask = uploads_dir / "mask_s15_retryable.png"
        orphan_mask = uploads_dir / "mask_s15_orphan.png"
        _create_dummy_file(retryable_prepared, b"retryable-prepared")
        _create_dummy_file(orphan_prepared, b"orphan-prepared")
        _create_dummy_file(retryable_mask, b"retryable-mask")
        _create_dummy_file(orphan_mask, b"orphan-mask")

        live_file = tmp_path / "s13_s15_live.png"
        _create_dummy_file(live_file, b"live-s13-s15")
        old_ts = datetime.utcnow() - FAILED_JOB_RETENTION - timedelta(minutes=15)
        recent_ts = datetime.utcnow() - timedelta(minutes=2)

        async with db_session() as session:
            live_media = await create_media_item(session, file_path=str(live_file))

            # 0) Standalone recent failed job -> MUST still be hard-deleted at startup (failed_ttl=0).
            standalone_recent_failed = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="failed",
                batch_id=None,
                created_at=recent_ts,
                completed_at=recent_ts,
                error="oom",
                parameters=json.dumps({"prompt": "SECRET_STANDALONE_FAILED_PROMPT_S16"}),
            )

            # 1) Legacy batch (batch_total=None) within FAILED_JOB_RETENTION -> unsettled & retryable!
            legacy_recent_ok = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                batch_id="batch-legacy-recent-s13",
                batch_total=None,
                result_media_id=live_media.id,
                created_at=recent_ts,
                completed_at=recent_ts,
                parameters=json.dumps({"prompt": "legacy recent completed"}),
            )
            legacy_recent_failed = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="failed",
                batch_id="batch-legacy-recent-s13",
                batch_total=None,
                created_at=recent_ts,
                completed_at=recent_ts,
                error="transient",
                parameters=json.dumps({
                    "prompt": "legacy recent retryable prompt",
                    "input_images": [str(retryable_prepared)],
                    "mask": str(retryable_mask),
                }),
            )

            # 2) Legacy batch (batch_total=None) older than FAILED_JOB_RETENTION -> settled & scrubbed!
            legacy_old_ok = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                batch_id="batch-legacy-old-s13",
                batch_total=None,
                result_media_id=live_media.id,
                created_at=old_ts,
                completed_at=old_ts,
                parameters=json.dumps({"prompt": "legacy old completed"}),
            )
            legacy_old_failed = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="failed",
                batch_id="batch-legacy-old-s13",
                batch_total=None,
                created_at=old_ts,
                completed_at=old_ts,
                error="oom",
                parameters=json.dumps({"prompt": "SECRET_LEGACY_OLD_FAILED_PROMPT_S13"}),
            )

            session.add_all([
                standalone_recent_failed,
                legacy_recent_ok,
                legacy_recent_failed,
                legacy_old_ok,
                legacy_old_failed,
            ])
            await session.commit()
            standalone_failed_id = standalone_recent_failed.id
            recent_failed_id = legacy_recent_failed.id
            old_failed_id = legacy_old_failed.id

        settings = get_settings()
        monkeypatch.setattr(type(settings), "get_upload_directory", lambda self: uploads_dir)

        try:
            # Exercise the exact startup sequence from backend/core/app.py:
            # cleanup_stale_jobs -> purge_failed_and_cancelled_jobs(failed_ttl=0, cancelled_ttl=0)
            # -> run_privacy_upgrade_sweep.
            generation_queue = get_generation_queue()
            await generation_queue.cleanup_stale_jobs()
            await generation_queue.purge_failed_and_cancelled_jobs(
                failed_ttl=timedelta(0),
                cancelled_ttl=timedelta(0),
            )
            await run_privacy_upgrade_sweep(profile_ids=[profile_id])

            async with db_session() as session:
                assert await session.get(GenerationJob, standalone_failed_id) is None

                kept_recent = await session.get(GenerationJob, recent_failed_id)
                assert kept_recent is not None
                recent_params = json.loads(kept_recent.parameters)
                assert recent_params.get("_scrubbed") is not True
                assert recent_params["prompt"] == "legacy recent retryable prompt"
                assert recent_params["input_images"] == [str(retryable_prepared)]
                assert recent_params["mask"] == str(retryable_mask)

                scrubbed_old = await session.get(GenerationJob, old_failed_id)
                assert scrubbed_old is not None
                old_params = json.loads(scrubbed_old.parameters)
                assert old_params.get("_scrubbed") is True
                assert "SECRET_LEGACY_OLD_FAILED_PROMPT_S13" not in (scrubbed_old.parameters or "")

            # S15 & S16: Unique prepared input and uploaded mask referenced ONLY by the retryable
            # failed sibling must survive the full startup + install sweep, while orphans are removed.
            assert retryable_prepared.exists()
            assert retryable_mask.exists()
            assert not orphan_prepared.exists()
            assert not orphan_mask.exists()
        finally:
            for p in (retryable_prepared, orphan_prepared, retryable_mask, orphan_mask):
                p.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_prepared_input_with_live_original_and_media_id_hash_reconciliation_and_unhashable_hashes(
        self, client, db_session, tmp_path: Path
    ):
        """S17 & S18:
        1. Positional slot with prepared input in cache_dir + stale ID + live _original_input_paths
           keeps the prepared slot, nulls the stale ID, and retains the live original's hash.
        2. Surviving inputs represented by integer, numeric-string, or dict media IDs resolve
           through the live ID-to-hash map so their hashes are preserved.
        3. Unhashable entries (list/dict/int/None) inside historical _original_input_hashes
           never raise TypeError and allow the profile sweep to complete cleanly.
        """
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        cache_dir = app_dirs.get_cache_dir()
        prepared_in_cache = cache_dir / "reference-prep-cache" / "s17_prepared_live_orig.png"
        _create_dummy_file(prepared_in_cache, b"prepared-copy-bytes-s17")

        live_img_a = tmp_path / "s17_live_a.png"
        live_img_b = tmp_path / "s17_live_b.png"
        live_img_c = tmp_path / "s17_live_c.png"
        _create_dummy_file(live_img_a, b"live-a-s17")
        _create_dummy_file(live_img_b, b"live-b-s17")
        _create_dummy_file(live_img_c, b"live-c-s17")

        async with db_session() as session:
            media_a = await create_media_item(session, file_path=str(live_img_a), file_hash="hash-live-a-s17")
            media_b = await create_media_item(session, file_path=str(live_img_b), file_hash="hash-live-b-s17")
            media_c = await create_media_item(session, file_path=str(live_img_c), file_hash="hash-live-c-s17")

            # Case 1: Positional stale ID on a prepared cache copy whose _original_input_paths[0] is live.
            job_prepared = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "prompt": "s17 prepared input with live original",
                    "input_media_ids": [999111, media_b.id],
                    "input_images": [str(prepared_in_cache), str(live_img_b)],
                    "_original_input_paths": [str(live_img_a), str(live_img_b)],
                    "_original_input_hashes": ["hash-live-a-s17", "hash-deleted-999111", "hash-live-b-s17"],
                }),
            )

            # Case 2: Surviving inputs stored as int ID, numeric-string ID, and dict media_id.
            job_media_ids = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_b.id,
                parameters=json.dumps({
                    "prompt": "s17 media id refs in input_images",
                    "input_media_ids": [999222],
                    "input_images": [media_a.id, str(media_b.id), {"media_id": media_c.id}],
                    "_original_input_hashes": [
                        "hash-live-a-s17",
                        "hash-live-b-s17",
                        "hash-live-c-s17",
                        "hash-deleted-999222",
                    ],
                }),
            )

            # Case 3 (S18): Unhashable list/dict entries inside historical _original_input_hashes.
            job_unhashable = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_c.id,
                parameters=json.dumps({
                    "prompt": "s18 unhashable entries in hashes",
                    "input_media_ids": [999333],
                    "input_images": [media_a.id],
                    "_original_input_hashes": [
                        ["nested", "list"],
                        {"bad": "dict"},
                        42,
                        None,
                        "hash-live-a-s17",
                        "hash-deleted-999333",
                    ],
                }),
            )

            session.add_all([job_prepared, job_media_ids, job_unhashable])
            await session.commit()
            id_prepared = job_prepared.id
            id_media_ids = job_media_ids.id
            id_unhashable = job_unhashable.id
            media_a_id, media_b_id, media_c_id = media_a.id, media_b.id, media_c.id

        try:
            stats = await run_privacy_upgrade_sweep_for_profile(profile_id)
            assert not stats.skipped

            async with db_session() as session:
                assert await is_profile_swept(session)

                p_prep = json.loads((await session.get(GenerationJob, id_prepared)).parameters)
                assert p_prep["input_media_ids"] == [None, media_b_id]
                assert p_prep["input_images"] == [str(prepared_in_cache), str(live_img_b)]
                assert p_prep["_original_input_paths"] == [str(live_img_a), str(live_img_b)]
                assert p_prep["_original_input_hashes"] == ["hash-live-a-s17", "hash-live-b-s17"]

                p_ids = json.loads((await session.get(GenerationJob, id_media_ids)).parameters)
                assert p_ids["input_media_ids"] == []
                assert p_ids["input_images"] == [media_a_id, str(media_b_id), {"media_id": media_c_id}]
                assert p_ids["_original_input_hashes"] == [
                    "hash-live-a-s17",
                    "hash-live-b-s17",
                    "hash-live-c-s17",
                ]

                p_unhash = json.loads((await session.get(GenerationJob, id_unhashable)).parameters)
                assert p_unhash["input_media_ids"] == [None]
                assert p_unhash["input_images"] == [media_a_id]
                assert p_unhash["_original_input_hashes"] == ["hash-live-a-s17"]
        finally:
            prepared_in_cache.unlink(missing_ok=True)

    @pytest.mark.asyncio
    async def test_mixed_input_refs_scrub_deleted_ids_and_malformed_paths_do_not_abort_sweep(
        self, client, db_session, tmp_path: Path
    ):
        """S17, S20 & S21:
        1. Mixed live+deleted dict refs (e.g. {"media_id": 999, "path": "<live path>"})
           scrub the deleted media_id in both positional and compact modes.
        2. Prepared dict refs {"media_id": 999, "path": "<existing prepared file>"} with a live
           original keep the prepared path and original hash while clearing media_id.
        3. Missing managed paths under reference-prep-cache (plain string or dict with deleted ID)
           and deleted-ID dicts pointing to missing unmanaged paths are dropped even when
           _original_input_paths is live (both positional and compact modes).
        4. Prepared entries encoding only a deleted ID via {"path": "999"} are dropped even
           when _original_input_paths is live (both positional and compact modes).
        5. Retained _original_input_paths dicts with a live path and an orphan managed path
           clear the orphan field and reconcile _original_input_hashes (both modes).
        6. Malformed historical paths (embedded NUL byte and self-referential symlink loop)
           do not raise ValueError/RuntimeError and allow the profile marker to be written.
        """
        profile_id, _, db = _current_profile_and_db()
        await _reset_sweep_markers(db)

        cache_dir = app_dirs.get_cache_dir()
        prep_pos = cache_dir / "reference-prep-cache" / "s20_prep_pos.png"
        prep_cmp = cache_dir / "reference-prep-cache" / "s20_prep_cmp.png"
        prep_dict_pos = tmp_path / "s20_unindexed_prep_pos.png"
        prep_dict_cmp = tmp_path / "s20_unindexed_prep_cmp.png"
        missing_managed = cache_dir / "reference-prep-cache" / "s20_missing_orphan.png"
        missing_managed.unlink(missing_ok=True)
        missing_unmanaged = tmp_path / "s20_missing_unmanaged.png"
        missing_unmanaged.unlink(missing_ok=True)
        _create_dummy_file(prep_pos, b"s20-prep-pos")
        _create_dummy_file(prep_cmp, b"s20-prep-cmp")
        _create_dummy_file(prep_dict_pos, b"s20-prep-dict-pos")
        _create_dummy_file(prep_dict_cmp, b"s20-prep-dict-cmp")

        symlink_loop = tmp_path / "s21_self_loop.png"
        symlink_loop.unlink(missing_ok=True)
        symlink_loop.symlink_to(symlink_loop)

        live_a = tmp_path / "s20_live_a.png"
        live_b = tmp_path / "s20_live_b.png"
        _create_dummy_file(live_a, b"s20-live-a")
        _create_dummy_file(live_b, b"s20-live-b")

        async with db_session() as session:
            media_a = await create_media_item(session, file_path=str(live_a), file_hash="hash-s20-a")
            media_b = await create_media_item(session, file_path=str(live_b), file_hash="hash-s20-b")

            # Positional:
            # slot 0: prepared cache path + orig dict with deleted media_id & live path -> keep slot, scrub media_id
            # slot 1: path dict {"path": "999888"} with live orig -> drop slot (deleted ID in path)
            # slot 2: prepared dict {"media_id": 999444, "path": unindexed prep} + live orig -> keep slot, clear media_id
            # slot 3: plain missing managed path in reference-prep-cache + live orig -> drop slot
            # slot 4: dict with deleted ID + missing managed path + live orig -> drop slot
            # slot 5: dict with deleted ID + missing unmanaged path + live orig -> drop slot
            # slot 6: live path + malformed NUL-byte relative orig path & self-referential symlink -> must not crash
            job_positional = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "prompt": "s20 s21 positional mixed refs",
                    "input_media_ids": [
                        media_a.id,
                        media_b.id,
                        media_a.id,
                        media_b.id,
                        media_a.id,
                        media_a.id,
                        media_b.id,
                    ],
                    "input_images": [
                        str(prep_pos),
                        {"path": "999888"},
                        {"media_id": 999444, "path": str(prep_dict_pos)},
                        str(missing_managed),
                        {"media_id": 999222, "path": str(missing_managed)},
                        {"media_id": 999111, "path": str(missing_unmanaged)},
                        str(symlink_loop),
                    ],
                    "_original_input_paths": [
                        {"media_id": 999777, "path": str(live_a)},
                        str(live_b),
                        str(live_a),
                        str(live_b),
                        str(live_a),
                        str(live_a),
                        "relative/bad\x00path.png",
                    ],
                    "_original_input_hashes": ["hash-s20-a", "hash-deleted-999777", "hash-s20-b"],
                }),
            )

            # Compact (len(input_media_ids) != len(input_images)):
            # slot 0: prepared cache path + orig dict with deleted media_id & live path -> keep slot, scrub media_id
            # slot 1: path dict {"path": "999666"} with live orig -> drop slot
            # slot 2: prepared dict {"media_id": 999333, "path": unindexed prep} + live orig -> keep slot, clear media_id
            # slot 3: plain missing managed path in reference-prep-cache + live orig -> drop slot
            # slot 4: dict with deleted ID + missing managed path + live orig -> drop slot
            # slot 5: dict with deleted ID + missing unmanaged path + live orig -> drop slot
            # slot 6: live path + malformed NUL-byte relative orig path -> sweep must not crash
            job_compact = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_b.id,
                parameters=json.dumps({
                    "prompt": "s20 s21 compact mixed refs",
                    "input_media_ids": [media_a.id],
                    "input_images": [
                        str(prep_cmp),
                        {"path": "999666"},
                        {"media_id": 999333, "path": str(prep_dict_cmp)},
                        str(missing_managed),
                        {"media_id": 999221, "path": str(missing_managed)},
                        {"media_id": 999110, "path": str(missing_unmanaged)},
                        str(live_b),
                    ],
                    "_original_input_paths": [
                        {"media_id": 999555, "path": str(live_a)},
                        str(live_b),
                        str(live_a),
                        str(live_b),
                        str(live_a),
                        str(live_a),
                        "relative/bad\x00compact.png",
                    ],
                    "_original_input_hashes": ["hash-s20-a", "hash-deleted-999555", "hash-s20-b"],
                }),
            )

            # Path-only scrub in retained _original_input_paths dict (both positional & compact)
            # must trigger _original_input_hashes reconciliation to remove stale hash.
            job_path_only_pos = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_a.id,
                parameters=json.dumps({
                    "prompt": "s20 path-only positional",
                    "input_media_ids": [media_a.id],
                    "input_images": [str(prep_pos)],
                    "_original_input_paths": [
                        {"path": str(live_a), "source_path": str(missing_managed)},
                    ],
                    "_original_input_hashes": ["hash-s20-a", "hash-stale-orphan-pos"],
                }),
            )
            job_path_only_cmp = GenerationJob(
                tool_id="comfyui:flux",
                generator_type="comfyui",
                generator_name="local",
                model_name="flux",
                folder_path=str(tmp_path),
                status="completed",
                result_media_id=media_b.id,
                parameters=json.dumps({
                    "prompt": "s20 path-only compact",
                    "input_media_ids": [],
                    "input_images": [str(prep_cmp)],
                    "_original_input_paths": [
                        {"path": str(live_b), "source_path": str(missing_managed)},
                    ],
                    "_original_input_hashes": ["hash-s20-b", "hash-stale-orphan-cmp"],
                }),
            )

            session.add_all([job_positional, job_compact, job_path_only_pos, job_path_only_cmp])
            await session.commit()
            id_pos = job_positional.id
            id_cmp = job_compact.id
            id_path_pos = job_path_only_pos.id
            id_path_cmp = job_path_only_cmp.id
            media_a_id, media_b_id = media_a.id, media_b.id

        try:
            stats = await run_privacy_upgrade_sweep_for_profile(profile_id)
            assert not stats.skipped

            async with db_session() as session:
                # S21: profile sweep completed cleanly and wrote its marker.
                assert await is_profile_swept(session)

                p_pos = json.loads((await session.get(GenerationJob, id_pos)).parameters)
                assert p_pos["input_media_ids"] == [media_a_id, media_a_id, media_b_id]
                assert p_pos["input_images"] == [
                    str(prep_pos),
                    {"media_id": None, "path": str(prep_dict_pos)},
                    str(symlink_loop),
                ]
                assert p_pos["_original_input_paths"] == [
                    {"media_id": None, "path": str(live_a)},
                    str(live_a),
                    "relative/bad\x00path.png",
                ]
                assert p_pos["_original_input_hashes"] == ["hash-s20-a", "hash-s20-b"]
                for deleted_token in (
                    "999777",
                    "999888",
                    "999444",
                    "999222",
                    "999111",
                    "s20_missing_orphan.png",
                    "s20_missing_unmanaged.png",
                ):
                    assert deleted_token not in json.dumps(p_pos)

                p_cmp = json.loads((await session.get(GenerationJob, id_cmp)).parameters)
                assert p_cmp["input_media_ids"] == [media_a_id]
                assert p_cmp["input_images"] == [
                    str(prep_cmp),
                    {"media_id": None, "path": str(prep_dict_cmp)},
                    str(live_b),
                ]
                assert p_cmp["_original_input_paths"] == [
                    {"media_id": None, "path": str(live_a)},
                    str(live_a),
                    "relative/bad\x00compact.png",
                ]
                assert p_cmp["_original_input_hashes"] == ["hash-s20-a", "hash-s20-b"]
                for deleted_token in (
                    "999555",
                    "999666",
                    "999333",
                    "999221",
                    "999110",
                    "s20_missing_orphan.png",
                    "s20_missing_unmanaged.png",
                ):
                    assert deleted_token not in json.dumps(p_cmp)

                p_path_pos = json.loads((await session.get(GenerationJob, id_path_pos)).parameters)
                assert p_path_pos["_original_input_paths"] == [
                    {"path": str(live_a), "source_path": None},
                ]
                assert p_path_pos["_original_input_hashes"] == ["hash-s20-a"]

                p_path_cmp = json.loads((await session.get(GenerationJob, id_path_cmp)).parameters)
                assert p_path_cmp["_original_input_paths"] == [
                    {"path": str(live_b), "source_path": None},
                ]
                assert p_path_cmp["_original_input_hashes"] == ["hash-s20-b"]
        finally:
            for p in (prep_pos, prep_cmp, prep_dict_pos, prep_dict_cmp, symlink_loop):
                p.unlink(missing_ok=True)
