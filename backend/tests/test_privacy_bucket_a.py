"""Focused unit & regression tests for Bucket A local privacy & permanent-deletion fixes (A1–A9)."""
import asyncio
import hashlib
import json
import os
import tempfile
import types
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from database import (
    Chat,
    ChatItem,
    Flow,
    GenerationJob,
    LLMTrace,
    ManagedArtifact,
    MediaAction,
    MediaItem,
    PostProcessingChainRun,
    Project,
    ToolState,
)


def _make_media(path: Path, **kwargs) -> MediaItem:
    raw = path.read_bytes() if path.exists() else b"media"
    defaults = dict(
        file_path=str(path),
        file_hash=hashlib.sha256(raw).hexdigest(),
        file_size=len(raw),
        file_format=path.suffix.lstrip(".") or "png",
        original_filename=path.name,
        width=16,
        height=16,
        megapixels=0.000256,
    )
    defaults.update(kwargs)
    return MediaItem(**defaults)


# ---------------------------------------------------------------------------
# A1: Provider temp asset deletion after download / job completion
# ---------------------------------------------------------------------------


class TestA1ProviderAssetDeletion:
    @pytest.mark.asyncio
    async def test_result_receipt_fetch_deletes_provider_assets_after_download(self, tmp_path):
        from providers.result_receipt import materialize_result

        deleted_ids: list[str] = []

        class FakeProvider:
            async def download_asset(self, asset_id: str) -> bytes:
                return f"bytes-{asset_id}".encode()

            async def delete_asset(self, asset_id: str):
                deleted_ids.append(asset_id)

        result_data = {
            "output": {
                "assets": [
                    {
                        "asset_id": "asset-out-0.png",
                        "role": "primary",
                        "sidecars": [
                            {"asset_id": "asset-sidecar-0.png", "role": "depth"}
                        ],
                    },
                    {
                        "asset_id": "asset-out-1.png",
                        "role": "secondary",
                    },
                ]
            }
        }

        res = await materialize_result(FakeProvider(), result_data)
        assert res.success is True
        assert len(res.outputs) == 2
        assert set(deleted_ids) == {"asset-out-0.png", "asset-sidecar-0.png", "asset-out-1.png"}

    @pytest.mark.asyncio
    async def test_result_receipt_fetch_tolerates_delete_asset_errors(self, tmp_path):
        from providers.result_receipt import materialize_result


        class UnsupportedDeleteProvider:
            async def download_asset(self, asset_id: str) -> bytes:
                return b"ok"

            async def delete_asset(self, asset_id: str):
                raise RuntimeError("404 Not Found")

        result_data = {
            "output": {
                "assets": [{"asset_id": "asset-404.png", "role": "primary"}]
            }
        }

        res = await materialize_result(UnsupportedDeleteProvider(), result_data)
        assert res.success is True
        assert res.output_data == b"ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["success", "error", "cancel"])
    async def test_jsonrpc_execute_deletes_uploaded_inputs_on_all_outcomes(self, tmp_path, mode):
        from providers.base import ProviderStatus
        from providers.jsonrpc import JsonRpcProvider, WebSocketProviderConfig

        img_path = tmp_path / "in.png"
        Image.new("RGB", (8, 8), color=(10, 20, 30)).save(img_path)

        provider = JsonRpcProvider(
            WebSocketProviderConfig(id="test-rpc", name="Test RPC", url="ws://127.0.0.1:9999")
        )
        uploaded: list[str] = []
        deleted: list[str] = []

        async def fake_upload(data: bytes, mime_type: str = "image/png", **kwargs):
            aid = f"up-{len(uploaded)}.png"
            uploaded.append(aid)
            return aid

        async def fake_delete(asset_id: str):
            deleted.append(asset_id)
            if asset_id == "up-0.png":
                raise RuntimeError("405 Method Not Allowed")

        async def fake_send_request(method: str, params: dict, timeout: float = 30.0, **kwargs):
            if mode == "error":
                raise RuntimeError("provider exploded")
            if mode == "cancel":
                raise asyncio.CancelledError()
            req_id = params["request_id"]
            provider._pending_executions[req_id].put_nowait(
                ("result", {"success": True, "output": {"assets": []}})
            )
            return {"accepted": True}

        provider.upload_asset = fake_upload
        provider.delete_asset = fake_delete
        provider._send_request = fake_send_request
        provider._status = ProviderStatus.CONNECTED
        provider._tools = [
            types.SimpleNamespace(
                id="demo",
                task_type="image-to-image",
                parameter_schema={
                    "type": "object",
                    "properties": {
                        "input_images": {"type": "array", "x-control": "image_picker"},
                    },
                },
            )
        ]

        async def _consume():
            events = []
            async for ev in provider.execute(
                "demo",
                {"input_images": [str(img_path)]},
                output_path=str(tmp_path / "out.png"),
            ):
                events.append(ev)
            return events

        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await _consume()
        elif mode == "error":
            with pytest.raises(RuntimeError, match="provider exploded"):
                await _consume()
        else:
            events = await _consume()
            assert len(events) >= 1

        assert uploaded == ["up-0.png"]
        assert deleted == ["up-0.png"]


# ---------------------------------------------------------------------------
# A3: WorkingDocument image_stacks/<doc_id>/ tracked as ManagedArtifact
# ---------------------------------------------------------------------------


class TestA3ImageStackManagedArtifact:
    @pytest.mark.asyncio
    async def test_working_document_image_stack_registered_and_deleted(self, db_session, tmp_path, monkeypatch):
        import app_dirs
        from asset_deletion_service import permanently_delete_asset
        from asset_service import create_asset_from_media, create_working_document
        from delete_operations import _process_profile

        profile_dir = tmp_path / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(app_dirs, "get_profile_dir", lambda profile_id=None: profile_dir)

        media_file = tmp_path / "base.png"
        Image.new("RGB", (16, 16), color=(100, 120, 140)).save(media_file)

        async with db_session() as session:
            media = _make_media(media_file)
            session.add(media)
            await session.flush()

            asset = await create_asset_from_media(session, media_id=media.id)
            doc = await create_working_document(session, asset_id=asset.id, editor_type="image_stack")
            await session.commit()
            asset_id = asset.id
            doc_id = doc.id

            expected_stack_dir = profile_dir / "image_stacks" / str(doc_id)
            artifacts = (
                await session.execute(
                    select(ManagedArtifact).where(
                        ManagedArtifact.owner_kind == "working_document",
                        ManagedArtifact.owner_id == str(doc_id),
                    )
                )
            ).scalars().all()
            assert any(Path(a.locator) == expected_stack_dir for a in artifacts)

        # Populate typical image stack files on disk
        (expected_stack_dir / "payloads").mkdir(parents=True, exist_ok=True)
        (expected_stack_dir / "cache").mkdir(parents=True, exist_ok=True)
        (expected_stack_dir / "document.json").write_text('{"secret":"layer"}', encoding="utf-8")
        (expected_stack_dir / "journal.jsonl").write_text('{"op":"stroke"}\n', encoding="utf-8")
        (expected_stack_dir / "payloads" / "p1.bin").write_bytes(b"payload")
        (expected_stack_dir / "cache" / "c1.png").write_bytes(b"cached")
        from image_stack_service import render_cache_dir
        render_cache = render_cache_dir("default", doc_id)
        assert expected_stack_dir.is_dir()

        async with db_session() as session:
            from asset_service import trash_asset

            await trash_asset(session, asset_id=asset_id)
            await permanently_delete_asset(session, asset_id=asset_id, profile_id="default")
            await session.commit()

        # The unlink manifest covers even a cache absent when deletion was queued.
        render_cache.mkdir(parents=True, exist_ok=True)
        (render_cache / "head-12345678.png").write_bytes(b"render")
        while await _process_profile("default"):
            pass
        assert not expected_stack_dir.exists()
        assert not render_cache.exists()


# ---------------------------------------------------------------------------
# A4: Track & purge local disk caches + uploads + chat workspaces
# ---------------------------------------------------------------------------


class TestA4LocalDiskCachesAndWorkspaces:
    @pytest.mark.asyncio
    async def test_tracked_derived_caches_purged_on_permanent_delete(self, db_session, tmp_path):
        from cache_tracking import track_derived_cache_paths
        from delete_operations import _process_profile, create_delete_operation

        media_file = tmp_path / "src.png"
        Image.new("RGB", (12, 12), color=(1, 2, 3)).save(media_file)

        ref_prep = tmp_path / "reference-prep-cache" / "prep_1.png"
        frame_strip = tmp_path / "frame-strip-cache" / "strip_1.jpg"
        ref_prep.parent.mkdir(parents=True, exist_ok=True)
        frame_strip.parent.mkdir(parents=True, exist_ok=True)
        ref_prep.write_bytes(b"prep")
        frame_strip.write_bytes(b"strip")

        async with db_session() as session:
            media = _make_media(media_file)
            session.add(media)
            await session.flush()
            media_id = media.id

            tracked = await track_derived_cache_paths(
                [str(ref_prep), str(frame_strip)],
                source_path=str(media_file),
                session=session,
            )
            assert tracked == [media_id]
            await session.commit()

        async with db_session() as session:
            media = await session.get(MediaItem, media_id)
            await create_delete_operation(session, profile_id="default", kind="media", media_items=[media])
            await session.commit()

        while await _process_profile("default"):
            pass
        assert not ref_prep.exists()
        assert not frame_strip.exists()

    def test_controlnet_cache_purged_for_file(self, tmp_path, monkeypatch):
        import app_dirs
        from controlnet import _file_hash, purge_cache_for_file

        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: tmp_path)
        src = tmp_path / "input.png"
        Image.new("RGB", (16, 16), color=(50, 60, 70)).save(src)

        cache_dir = tmp_path / "controlnet-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        file_hash = _file_hash(str(src))
        cached = cache_dir / f"{file_hash}_canny_deadbeef.png"
        unrelated = cache_dir / "ffffffffffffffff_canny_deadbeef.png"
        cached.write_bytes(b"cn-preview")
        unrelated.write_bytes(b"other-preview")

        removed = purge_cache_for_file(src)
        assert removed == 1
        assert not cached.exists()
        assert unrelated.exists()

    def test_package_runs_hardlink_and_package_renders_purged_for_media(self, tmp_path, monkeypatch):
        import app_dirs
        from packages.cache import cache_root, purge_caches_for_media, render_root

        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: tmp_path)

        bundle_dir = tmp_path / "demo.stimmapackage"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        payload = bundle_dir / "frame.png"
        payload.write_bytes(b"secret-package-bytes")
        (bundle_dir / "manifest.json").write_text(
            json.dumps({"runs": [{"cache_key": "runkey-abc"}]}),
            encoding="utf-8",
        )

        run_dir = cache_root("default") / "runkey-abc"
        run_dir.mkdir(parents=True, exist_ok=True)
        hardlinked = run_dir / "frame.png"
        os.link(payload, hardlinked)
        (run_dir / "run.json").write_text(
            json.dumps({"cache_key": "runkey-abc", "input_hashes": ["hash-in-1"]}),
            encoding="utf-8",
        )

        run_by_input = cache_root("default") / "runkey-by-input"
        run_by_input.mkdir(parents=True, exist_ok=True)
        (run_by_input / "run.json").write_text(
            json.dumps({"cache_key": "runkey-by-input", "input_hashes": ["hash-media-1"]}),
            encoding="utf-8",
        )
        render_dir = render_root("default") / "ha" / "hash-media-1"
        render_dir.mkdir(parents=True, exist_ok=True)
        (render_dir / "render.png").write_bytes(b"rendered")

        removed = purge_caches_for_media(
            "default",
            file_path=str(bundle_dir),
            file_hash="hash-media-1",
        )
        assert removed >= 3
        assert not run_dir.exists()
        assert not run_by_input.exists()
        assert not render_dir.exists()

    def test_vision_payload_uses_tracked_dir_not_os_tmp_and_purges(self, tmp_path, monkeypatch):
        import app_dirs
        import agent.v2.vision_payload as vp

        cache_dir = tmp_path / "cache"
        ws_dir = tmp_path / "chat-ws"
        cache_dir.mkdir(parents=True, exist_ok=True)
        ws_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: cache_dir)

        img = Image.new("RGB", (64, 64), color=(20, 40, 60))
        out_ws = vp.write_agent_jpeg(img, ephemeral_dir=ws_dir / ".agent-vision")
        out_ephemeral = vp.write_agent_jpeg(img)

        assert out_ws.parent == ws_dir / ".agent-vision"
        assert out_ephemeral.parent == cache_dir / "agent-vision" / "ephemeral"
        assert out_ws.is_file() and out_ephemeral.is_file()
        assert vp.is_ephemeral_vision_path(out_ws) is True
        assert vp.is_ephemeral_vision_path(out_ephemeral) is True

        assert vp.purge_ephemeral_vision_path(out_ws) is True
        assert vp.purge_ephemeral_vision_path(out_ephemeral) is True
        assert not out_ws.exists()
        assert not out_ephemeral.exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["queued", "assigned", "processing"])
    async def test_consumed_mask_upload_cleaned_up_only_when_unreferenced(self, db_session, tmp_path, monkeypatch, status):
        from generation_queue import GenerationQueue

        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        mask_free = upload_dir / "mask_free.png"
        mask_busy = upload_dir / "mask_busy_é.png"
        mask_free.write_bytes(b"mask1")
        mask_busy.write_bytes(b"mask2")

        fake_settings = types.SimpleNamespace(get_upload_directory=lambda: upload_dir)
        monkeypatch.setattr("config.get_settings", lambda: fake_settings)

        async with db_session() as session:
            active_job = GenerationJob(
                status=status,
                task_type="inpaint",
                generator_type="jsonrpc",
                generator_name="test",
                model_name="demo",
                tool_id="t",
                folder_path=str(tmp_path),
                parameters=json.dumps({"mask": str(mask_busy)}),
            )
            session.add(active_job)
            await session.commit()

        mgr = GenerationQueue()
        fake_db = types.SimpleNamespace(async_session_maker=db_session)
        monkeypatch.setattr(mgr, "_get_db", lambda profile_id="default": fake_db)
        await mgr._cleanup_consumed_upload_files("default", 99991, {"mask": str(mask_free)})
        await mgr._cleanup_consumed_upload_files("default", 99992, {"mask": str(mask_busy)})

        assert not mask_free.exists()
        assert mask_busy.exists()

    @pytest.mark.asyncio
    async def test_chat_permanent_delete_removes_chat_and_project_workspaces(self, db_session, tmp_path, monkeypatch):
        import app_dirs
        from chat_deletion_service import _finalize_one_chat
        from delete_operations import _process_profile

        data_dir = tmp_path / "data"
        cache_dir = tmp_path / "cache"
        project_root = tmp_path / "proj"
        data_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)
        project_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(app_dirs, "get_data_dir", lambda: data_dir)
        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: cache_dir)
        monkeypatch.setattr(
            app_dirs,
            "get_profile_dir",
            lambda modifier="", profile_id="default": data_dir / (profile_id or "default"),
        )

        async with db_session() as session:
            proj = Project(name="Secret Project", root_path=str(project_root))
            session.add(proj)
            await session.flush()

            chat = Chat(name="Secret Chat", project_id=proj.id, deleted_at=datetime.utcnow() - timedelta(minutes=5))
            session.add(chat)
            await session.flush()
            chat_id = chat.id

            default_ws = data_dir / "default" / "chats" / str(chat_id) / "workspace"
            legacy_ws = cache_dir / "profiles" / "default" / "workspaces" / str(chat_id)
            proj_ws = project_root / "chats" / str(chat_id) / "workspace"
            ephemeral_jpg = cache_dir / "agent-vision" / "ephemeral" / "chat_snap.jpg"
            for d in (default_ws, legacy_ws, proj_ws, ephemeral_jpg.parent):
                d.mkdir(parents=True, exist_ok=True)
            (default_ws / "notes.md").write_text("private notes", encoding="utf-8")
            (legacy_ws / "old.txt").write_text("legacy", encoding="utf-8")
            (proj_ws / "render.png").write_bytes(b"proj-bytes")
            ephemeral_jpg.write_bytes(b"jpg")

            session.add(
                ChatItem(
                    chat_id=chat_id,
                    item_type="tool_result",
                    tool_result=json.dumps({"__view_image__": True, "path": str(ephemeral_jpg)}),
                )
            )
            await session.commit()

        async with db_session() as session:
            await _finalize_one_chat(
                session,
                chat_id=chat_id,
                cutoff=datetime.utcnow(),
                profile_id="default",
            )
            await session.commit()

        while await _process_profile("default"):
            pass
        assert not (data_dir / "default" / "chats" / str(chat_id)).exists()
        assert not legacy_ws.exists()
        assert not (project_root / "chats" / str(chat_id)).exists()
        assert not ephemeral_jpg.exists()


# ---------------------------------------------------------------------------
# A5: Receipt cleanup on cancel & multi-output per-file receipt deletion
# ---------------------------------------------------------------------------


class TestA5ReceiptCleanup:
    def test_purge_receipt_file_scrubs_single_output_then_removes_dir(self, tmp_path):
        from providers.result_receipt import purge_receipt_file

        receipt_dir = tmp_path / ".stp-receipts" / "job123"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        r0 = receipt_dir / "render_0.png"
        r1 = receipt_dir / "render_1.png"
        r0.write_bytes(b"image-zero")
        r1.write_bytes(b"image-one")
        (receipt_dir / "hashes.json").write_text(
            json.dumps({
                "render_0.png": {"asset_id": "a0", "sha256": "h0"},
                "render_1.png": {"asset_id": "a1", "sha256": "h1"},
            }),
            encoding="utf-8",
        )
        (receipt_dir / "result.json").write_text(
            json.dumps({
                "result": {
                    "output": {
                        "assets": [
                            {"asset_id": "a0", "filename": "render_0.png"},
                            {"asset_id": "a1", "filename": "render_1.png"},
                        ]
                    }
                }
            }),
            encoding="utf-8",
        )

        purge_receipt_file(str(r1))
        assert not r1.exists()
        assert r0.exists()
        assert receipt_dir.is_dir()

        hashes = json.loads((receipt_dir / "hashes.json").read_text(encoding="utf-8"))
        assert list(hashes.keys()) == ["render_0.png"]
        result = json.loads((receipt_dir / "result.json").read_text(encoding="utf-8"))
        assert [a["asset_id"] for a in result["result"]["output"]["assets"]] == ["a0"]

        purge_receipt_file(str(r0))
        assert not receipt_dir.exists()

    def test_purge_receipt_path_removes_cancelled_receipt_dir(self, tmp_path):
        from providers.result_receipt import purge_receipt_path

        receipt_dir = tmp_path / ".stp-receipts" / "cancelled-key"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        (receipt_dir / "render_0.png").write_bytes(b"cancelled-bytes")
        (receipt_dir / "result.json").write_text("{}", encoding="utf-8")

        purge_receipt_path(str(receipt_dir))
        assert not receipt_dir.exists()


# ---------------------------------------------------------------------------
# A6 & A8-backend: DB prompt/lineage gaps, LLMTrace, flow_runtime, ToolState
# ---------------------------------------------------------------------------


class TestA6AndA8DatabaseScrubbing:
    def test_input_cleanup_preserves_slot_alignment_and_unrelated_numbers(self):
        from utils.lineage import scrub_media_parameters

        params = {
            "input_media_ids": [12, 23], "input_images": ["prepared.png", "kept.png"],
            "_original_input_paths": ["old.png", "kept.png"],
            "_input_crops": [{"x": 8}, {"x": 12}],
            "keyframes": [{"media": "media:12"}, {"media": "external.png"}, {"media": "old.png"},
                          {"media": "prepared.png"}, {"media": 23, "at": 12}],
            "keyframes_media_ids": [12, None, None, 12, 23],
            "seed": 12, "loras": [{"id": 12}],
        }
        assert scrub_media_parameters(params, {12}, {"old.png"})
        assert params["input_images"] == params["_original_input_paths"] == ["kept.png"]
        assert params["input_media_ids"] == [23] and params["_input_crops"] == [{"x": 12}]
        assert params["keyframes"] == [{"media": "external.png"}, {"media": 23, "at": 12}]
        assert params["keyframes_media_ids"] == [None, 23]
        assert params["seed"] == 12 and params["loras"] == [{"id": 12}]
        assert not scrub_media_parameters(params, {12}, {"old.png"})

    @pytest.mark.asyncio
    async def test_multi_output_jobs_chain_runs_media_actions_and_tool_state_scrubbed(self, db_session, tmp_path):
        from delete_operations import _batch_scrub_references

        f1 = tmp_path / "m1.png"
        f2 = tmp_path / "m2.png"
        f_keep = tmp_path / "keep.png"
        for p in (f1, f2, f_keep):
            p.write_bytes(b"x")

        async with db_session() as session:
            m1 = _make_media(f1, file_hash="h1")
            m2 = _make_media(f2, file_hash="h2")
            m_keep = _make_media(f_keep, file_hash="hkeep")
            session.add_all([m1, m2, m_keep])
            await session.flush()

            multi_job = GenerationJob(
                status="completed",
                task_type="text-to-image",
                generator_type="jsonrpc",
                generator_name="test",
                model_name="demo",
                tool_id="demo",
                folder_path=str(tmp_path),
                parameters="{}",
                result_media_id=m1.id,
                result_media_ids=json.dumps([m1.id, m2.id]),
            )
            surviving_job = GenerationJob(
                status="completed",
                task_type="image-to-image",
                generator_type="jsonrpc",
                generator_name="test",
                model_name="demo",
                tool_id="demo",
                folder_path=str(tmp_path),
                result_media_id=m_keep.id,
                parameters=json.dumps({
                    "prompt": "keep prompt",
                    "source_media_id": m1.id,
                    "inspired_by_media_id": str(m1.id),
                    "seed": m1.id,
                    "input_videos": [m1.id, str(m1.id), m_keep.id],
                    "input_video_media_ids": [str(m1.id), m_keep.id],
                    "input_images": [
                        m1.id, str(m1.id),
                        {"media_id": m1.id, "path": str(f1)},
                        {"media_id": m_keep.id, "path": str(f_keep)},
                    ],
                }),
            )
            session.add_all([multi_job, surviving_job])
            await session.flush()

            chain_run = PostProcessingChainRun(
                job_id=surviving_job.id,
                status="completed",
                base_media_id=m1.id,
                last_good_media_id=m1.id,
                final_media_id=m1.id,
                chain=json.dumps([]),
                step_index=1,
                step_count=1,
                step_results=json.dumps([{"output_media_id": m1.id}]),
            )
            act_direct = MediaAction(media_id=m1.id, action="GENERATED")
            act_edited = MediaAction(
                media_id=m_keep.id,
                action="EDITED",
                detail=json.dumps({"result_media_id": m1.id}),
            )
            act_keep = MediaAction(media_id=m_keep.id, action="GENERATED")
            tool_state_key = f"test:tool-{uuid.uuid4().hex[:8]}"
            tool_state = ToolState(
                full_tool_id=tool_state_key,
                state=json.dumps({
                    "inputImages": [
                        {"mediaId": m1.id, "path": str(f1)},
                        {"mediaId": m_keep.id, "path": str(f_keep)},
                    ],
                    "remixSource": {"mediaId": m1.id, "promptSnippet": "secret"},
                    "videoImages": {
                        "startImage": {"mediaId": m1.id, "path": str(f1)},
                        "endImage": {"mediaId": m_keep.id, "path": str(f_keep)},
                    },
                }),
            )
            session.add_all([chain_run, act_direct, act_edited, act_keep, tool_state])
            await session.commit()

            m1_id, m2_id, m_keep_id = m1.id, m2.id, m_keep.id
            multi_id, surv_id = multi_job.id, surviving_job.id
            chain_id = chain_run.id
            act_direct_id, act_edited_id, act_keep_id = act_direct.id, act_edited.id, act_keep.id

        async with db_session() as session:
            await _batch_scrub_references(session, [m1_id])
            await session.commit()

        async with db_session() as session:
            mj = await session.get(GenerationJob, multi_id)
            assert mj is not None
            assert json.loads(mj.result_media_ids) == [m2_id]
            assert mj.result_media_id == m2_id

            sj = await session.get(GenerationJob, surv_id)
            params = json.loads(sj.parameters)
            assert params.get("source_media_id") is None
            assert params["inspired_by_media_id"] is None
            assert params["seed"] == m1_id
            assert params["input_videos"] == params["input_video_media_ids"] == [m_keep_id]
            assert len(params["input_images"]) == 1
            assert params["input_images"][0]["media_id"] == m_keep_id

            assert await session.get(PostProcessingChainRun, chain_id) is None

            assert await session.get(MediaAction, act_direct_id) is None
            assert await session.get(MediaAction, act_edited_id) is None
            assert await session.get(MediaAction, act_keep_id) is not None

            ts = await session.get(ToolState, tool_state_key)
            st = json.loads(ts.state)
            assert [img["mediaId"] for img in st["inputImages"]] == [m_keep_id]
            assert st["remixSource"] is None
            assert st["videoImages"]["startImage"] is None
            assert st["videoImages"]["endImage"]["mediaId"] == m_keep_id

        async with db_session() as session:
            await _batch_scrub_references(session, [m2_id])
            await session.commit()

        async with db_session() as session:
            assert await session.get(GenerationJob, multi_id) is None

    @pytest.mark.asyncio
    async def test_scrub_chat_asset_references_matches_prefixed_asset_id_keys(self, db_session):
        from asset_deletion_service import _scrub_chat_asset_references

        async with db_session() as session:
            chat = Chat(name="Asset Ref Chat")
            session.add(chat)
            await session.flush()

            item = ChatItem(
                chat_id=chat.id,
                item_type="tool_result",
                item_metadata=json.dumps({
                    "source_asset_id": 4242,
                    "element_asset_id": 4242,
                    "nested": {"ref_asset_id": 4242, "keep": "yes"},
                }),
            )
            session.add(item)
            await session.commit()
            item_id = item.id

        async with db_session() as session:
            await _scrub_chat_asset_references(session, {4242})
            await session.commit()

        async with db_session() as session:
            updated = await session.get(ChatItem, item_id)
            meta = json.loads(updated.item_metadata)
            assert "4242" not in updated.item_metadata
            assert meta["nested"]["keep"] == "yes"

    @pytest.mark.asyncio
    async def test_llm_traces_deleted_on_delete_chat_item_and_clear_chat(self, client, db_session):
        async with db_session() as session:
            chat = Chat(name="Trace Chat")
            session.add(chat)
            await session.flush()

            i1 = ChatItem(chat_id=chat.id, item_type="tool_call", tool_call_id="tc-1", message_text="secret 1")
            i2 = ChatItem(chat_id=chat.id, item_type="tool_call", tool_call_id="tc-2", message_text="secret 2")
            session.add_all([i1, i2])
            await session.flush()

            t1 = LLMTrace(chat_id=chat.id, tool_call_id="tc-1", trace_type="agent", model="m", messages="[]", response="{}")
            t2 = LLMTrace(chat_id=chat.id, tool_call_id="tc-2", trace_type="agent", model="m", messages="[]", response="{}")
            t_orphan = LLMTrace(chat_id=chat.id, tool_call_id=None, trace_type="agent", model="m", messages="[]", response="{}")
            session.add_all([t1, t2, t_orphan])
            await session.commit()
            chat_id, i1_id, t1_id, t2_id = chat.id, i1.id, t1.id, t2.id

        resp = await client.delete(f"/api/chats/items/{i1_id}")
        assert resp.status_code == 200
        async with db_session() as session:
            assert await session.get(LLMTrace, t1_id) is None
            assert await session.get(LLMTrace, t2_id) is not None

        resp = await client.post(f"/api/chats/{chat_id}/clear")
        assert resp.status_code == 200
        async with db_session() as session:
            remaining = (
                await session.execute(select(LLMTrace).where(LLMTrace.chat_id == chat_id))
            ).scalars().all()
            assert remaining == []

    @pytest.mark.asyncio
    async def test_flow_runtime_secure_delete_and_media_scrub_and_permanent_purge(
        self, client, db_session, tmp_path, monkeypatch
    ):
        import app_dirs
        import flow_runtime.equation_store as eq_mod
        import flow_runtime.graph_db as graph_db
        import flow_runtime.state_db as state_db
        from flow_runtime.equation_store import EquationStore

        profile_dir = tmp_path / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(app_dirs, "get_profile_dir", lambda profile_id=None: profile_dir)

        # 1. Verify PRAGMA secure_delete = ON across state_db, graph_db, and equation_store
        state_path = profile_dir / "flows" / "77" / "state.db"
        state_db.create_flow_state_db(state_path)
        s_conn = state_db._connect(state_path)
        assert s_conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        s_conn.close()

        g_conn = graph_db._connect(state_path)
        assert g_conn.execute("PRAGMA secure_delete").fetchone()[0] == 1

        eq_store = EquationStore(tmp_path / "eq-store")
        eq_store.initialize()
        monkeypatch.setattr(eq_mod, "get_equation_store", lambda profile_id=None: eq_store)
        eq_conn = eq_store._connect()
        assert eq_conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        eq_conn.close()

        # 2. Populate equation_store and state.db with deleted media_id 909
        blob_del = eq_store.write_blob(b"secret-blob")
        blob_keep = eq_store.write_blob(b"keep-blob")
        eq_store.insert(
            "call-del",
            "generate",
            result_small={"media_id": 909},
            result_media_ids=[909],
            result_blob_hash=blob_del,
            size_bytes=11,
        )
        eq_store.insert(
            "call-keep",
            "generate",
            result_small={"media_id": 1001},
            result_media_ids=[1001],
            result_blob_hash=blob_keep,
            size_bytes=9,
        )

        g_conn.execute(
            "INSERT INTO equations (equation_key, equation_type, status, result, result_media_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("eq-del", "generate", "completed", json.dumps({"media_id": 909}), json.dumps([909]), "2026-01-01T00:00:00"),
        )
        g_conn.execute(
            "INSERT INTO equations (equation_key, equation_type, status, result, result_media_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("eq-keep", "generate", "completed", json.dumps({"media_id": 1001}), json.dumps([1001]), "2026-01-01T00:00:00"),
        )
        g_conn.commit()
        g_conn.close()

        scrubbed = graph_db.scrub_deleted_media_across_flows(media_ids={909}, profile_id="default")
        assert scrubbed >= 2

        assert eq_store.lookup("call-del") is None
        assert eq_store.lookup("call-keep") is not None
        assert eq_store.read_blob(blob_del) is None
        assert eq_store.read_blob(blob_keep) == b"keep-blob"

        st_check = graph_db._connect(state_path)
        del_row = st_check.execute(
            "SELECT result, result_media_ids FROM equations WHERE equation_key = 'eq-del'"
        ).fetchone()
        assert del_row is not None
        assert del_row[0] is None
        assert json.loads(del_row[1]) == []
        keep_row = st_check.execute(
            "SELECT result_media_ids FROM equations WHERE equation_key = 'eq-keep'"
        ).fetchone()
        assert json.loads(keep_row[0]) == [1001]
        st_check.close()

        # 3. Permanent flow deletion purges flow storage directory
        async with db_session() as session:
            flow = Flow(name="Disposable Flow")
            session.add(flow)
            await session.commit()
            flow_id = flow.id

        flow_dir = profile_dir / "flows" / str(flow_id)
        flow_dir.mkdir(parents=True, exist_ok=True)
        (flow_dir / "state.db").write_bytes(b"db")
        resp = await client.delete(f"/api/flows/{flow_id}?permanent=true")
        assert resp.status_code == 200
        assert not flow_dir.exists()
        assert graph_db.purge_flow_storage(77, profile_id="default") is True
        assert not (profile_dir / "flows" / "77").exists()


# ---------------------------------------------------------------------------
# A7: Stop logging prompts, search queries, and raw LLM error bodies
# ---------------------------------------------------------------------------


class TestA7NoSensitiveLogging:
    def test_slowtrace_redacts_search_queries_and_paths(self):
        from core.slowtrace import _sanitize_query_string

        assert _sanitize_query_string("pin=1234") == "pin=[redacted]"
        sanitized = _sanitize_query_string(
            "limit=50&sort_by=created_desc&prompt_query=secret+castle&similar_to_text=private+face&q=hidden&source_path=/secret/file.png"
        )
        assert sanitized is not None
        assert "limit=50" in sanitized
        assert "sort_by=created_desc" in sanitized
        assert "secret" not in sanitized
        assert "private" not in sanitized
        assert "hidden" not in sanitized
        assert "/secret/file.png" not in sanitized
        assert "prompt_query=[redacted]" in sanitized
        assert "similar_to_text=[redacted]" in sanitized
        assert "q=[redacted]" in sanitized
        assert "source_path=[redacted]" in sanitized

    def test_llm_http_provider_error_omits_raw_body_and_prompt(self, caplog):
        from llm_http import _provider_http_error

        secret_prompt = "ULTRA_SECRET_USER_PROMPT_XYZ"
        resp = httpx.Response(
            400,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                    "param": "messages",
                    "message": f"Prompt rejected: {secret_prompt}",
                }
            },
            request=httpx.Request("POST", "https://api.example.invalid/v1/messages"),
        )
        with caplog.at_level("WARNING"):
            err = _provider_http_error(resp, provider="test-provider")

        assert err.response.status_code == 400
        assert secret_prompt not in caplog.text
        assert "invalid_request_error" in caplog.text
        assert "context_length_exceeded" in caplog.text

    def test_prompt_programs_and_generation_routes_do_not_log_prompts(self):
        backend_root = Path(__file__).resolve().parent.parent
        vp_src = (backend_root / "prompt_programs" / "variant_pools.py").read_text(encoding="utf-8")
        suggest_src = (backend_root / "prompt_programs" / "suggest.py").read_text(encoding="utf-8")
        gen_src = (backend_root / "routes" / "generation.py").read_text(encoding="utf-8")

        assert "job.slot.words" not in vp_src or "logger." not in "\n".join(
            line for line in vp_src.splitlines() if "job.slot.words" in line
        )
        assert "str(reply)[:160]" not in suggest_src
        assert "Parsed config JSON" not in gen_src
        assert "LLM output:" not in gen_src
