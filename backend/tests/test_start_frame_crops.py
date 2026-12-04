import asyncio
import json
import subprocess
import threading
from pathlib import Path

import pytest
from PIL import Image

import app_dirs
import start_frame_crops as crops
from config import get_settings
from database import GenerationJob, MediaItem, MediaLineage
from database_registry import get_database_registry
from providers.base import ExecutionResult
from tests.helpers.generation import create_generation_job
from tests.helpers.media import create_media_item


@pytest.mark.asyncio
async def test_attempts_own_their_crops_through_retry_cancel_and_ingest(
    tmp_path, generation_queue, generation_db_session, generation_client, test_provider, monkeypatch,
):
    queue = generation_queue
    source = tmp_path / "source.png"
    im = Image.new("RGB", (100, 100), "red")
    im.paste("blue", (0, 0, 100, 10))
    im.save(source)
    async with generation_db_session() as session:
        media = await create_media_item(session, file_path=source, materialize_asset=True)
    params = {"input_images": [media.id], "input_media_ids": [media.id], "_start_frame_crop_shape": [16, 9]}
    submitted = dict(generator_name="test", model_name="test-model", folder_path="",
                     task_type="image-to-video", tool_id="test:text-to-image:test-model", parameters=params)
    first, second, unstarted = [await queue.submit_job(**submitted) for _ in range(3)]
    root = crops.cache_dir("default")
    assert not root.exists()
    assert await queue.cancel_job(unstarted, "default")
    started = asyncio.Queue()
    gates = {}

    async def execute(*, parameters, request_id, output_path, **kwargs):
        path = Path(parameters["input_images"][0])
        assert path.parent == root
        assert "_start_frame_crop_shape" not in parameters
        with Image.open(path) as cropped:
            assert cropped.size == (100, 56)
            assert cropped.getpixel((50, 0)) == (255, 0, 0)
        gate = asyncio.Future()
        gates[path] = gate
        await started.put(path)
        error = await gate
        if error:
            yield ExecutionResult(success=False, error=error)
        else:
            subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path),
                            "-frames:v", "1", "-c:v", "mpeg4", output_path], check=True)
            yield ExecutionResult(success=True, metadata={})

    monkeypatch.setattr(test_provider, "execute", execute)

    async def run(job_id):
        async with generation_db_session() as session:
            job = await session.get(GenerationJob, job_id)
            assert json.loads(job.parameters)["input_images"] == [media.id]
        await queue._process_job(job, "default")

    async def begin(job_id):
        worker = asyncio.create_task(run(job_id))
        return worker, await asyncio.wait_for(started.get(), 5)

    worker1, path1 = await begin(first)
    worker2, path2 = await begin(second)
    assert path1 != path2
    gates[path1].set_result("provider disconnected")
    await worker1
    assert (await queue.get_job(first))["status"] == "queued"
    assert not path1.exists() and path2.exists()
    assert await queue.cancel_job(second, "default")
    assert path2.exists()  # The provider still owns this attempt.
    gates[path2].set_result("cancelled")
    await worker2
    assert not path2.exists()
    worker, path3 = await begin(first)
    gates[path3].set_result("render failed")
    await worker
    assert (await queue.get_job(first))["status"] == "failed"
    assert not path3.exists()
    retry = await generation_client.post(f"/api/generate/jobs/{first}/retry")
    assert retry.status_code == 200
    worker, path4 = await begin(first)
    gates[path4].set_result(None)
    await worker
    await queue._await_finalizers()
    finished = await queue.get_job(first)
    assert finished["status"] == "completed"
    assert len({path1, path2, path3, path4}) == 4
    assert not list(root.iterdir())
    async with generation_db_session() as session:
        item = await session.get(MediaItem, finished["result_media_id"])
        assert finished["result_asset_id"] and Path(item.file_path).is_file()
        assert json.loads(item.generation_metadata)["source_inputs"][0]["media_id"] == media.id
    assert source.exists()


@pytest.mark.asyncio
async def test_startup_recovers_interrupted_and_legacy_files(generation_db_session, tmp_path):
    registry = get_database_registry()
    profiles = get_settings().profiles
    crashed = crops.new_crop_path("default")
    crashed.write_bytes(b"partial")
    other = crops.new_crop_path("other")
    other.write_bytes(b"unrelated profile")
    staging = app_dirs.get_managed_staging_dir("default", "generated")
    staging.mkdir(parents=True, exist_ok=True)
    files = [staging / f"frame_{i}_16x9_1770000000000.png" for i in range(1, 6)]
    orphan, active, retryable, tracked, link = files
    lineage = staging / "frame_7_16x9_1770000000000.png"
    metadata = staging / "frame_8_16x9_1770000000000.png"
    inherited = staging / "frame_9_16x9_1770000000000.png"
    unrelated = staging / "frame_preview.png"
    for path in [orphan, active, retryable, tracked, unrelated, lineage, metadata, inherited]:
        Image.new("RGB", (16, 9)).save(path)
    mismatched = staging / "frame_6_8x8_1770000000000.png"
    Image.new("RGB", (16, 9)).save(mismatched)
    link.symlink_to(unrelated)
    async with generation_db_session() as session:
        child = await create_media_item(session, file_path=tracked, generation_metadata=json.dumps({
            "source_inputs": [{"file_path": str(metadata)}],
            "lineage_trace": [{"source_inputs": [{"file_path": str(inherited)}]}]}))
        session.add(MediaLineage(media_id=child.id, source_file_path=str(lineage), task_type="image-to-video"))
        for path, status in [(active, "queued"), (retryable, "failed")]:
            job = await create_generation_job(session, status=status)
            job.parameters = json.dumps({"input_images": [str(path)]})
        await session.commit()
    await crops.recover_start_frame_crops(profiles, registry)
    assert not crashed.exists() and not orphan.exists()
    assert all(p.exists() for p in (other, active, retryable, tracked, unrelated, mismatched, link, lineage, metadata, inherited))
    external = tmp_path / "external"
    external.mkdir()
    same_name = external / orphan.name
    same_name.touch()
    staging.rename(staging.with_name("original"))
    staging.symlink_to(external, target_is_directory=True)
    try:
        await crops.recover_start_frame_crops(profiles, registry)
        assert same_name.exists()
    finally:
        staging.unlink()
        staging.with_name("original").rename(staging)

@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "cancel", "cancel_after_read", "encoding", "readonly", "symlink_loop", "shutdown"])
async def test_pre_dispatch_crop_outcomes(case, generation_db_session, generation_queue, test_provider,
                                          tmp_path, monkeypatch):
    source = tmp_path / "source.jpg"
    Image.new("CMYK", (100, 100)).save(source)
    async with generation_db_session() as session:
        media = await create_media_item(session, file_path=source)
        job = await create_generation_job(session, folder_path=str(tmp_path))
        start_id = 999999 if case == "missing" else media.id
        job.parameters = json.dumps({"input_images": [start_id, media.id], "_start_frame_crop_shape": [16, 9]})
        await session.commit()
    calls = []

    async def execute(*, parameters, **kwargs):
        calls.append(parameters["input_images"])
        yield ExecutionResult(success=False, error="fixture complete")

    monkeypatch.setattr(test_provider, "execute", execute)
    if case == "symlink_loop":
        root = tmp_path / "loop"
        root.symlink_to(root, target_is_directory=True)
        monkeypatch.setattr(crops, "cache_dir", lambda profile_id: root)
        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: tmp_path)
    if case == "readonly":
        def deny_cache(profile_id):
            raise PermissionError("cache is read-only")
        monkeypatch.setattr(crops, "new_crop_path", deny_cache)
    if case == "cancel_after_read":
        from sqlalchemy.ext.asyncio import AsyncSession
        close = AsyncSession.__aexit__
        cancelled_after_read = False

        async def cancel_on_close(session, *args):
            nonlocal cancelled_after_read
            await close(session, *args)
            if not cancelled_after_read and ("default", job.id) in generation_queue._dispatch_guards:
                cancelled_after_read = True
                assert await generation_queue.cancel_job(job.id, "default")

        monkeypatch.setattr(AsyncSession, "__aexit__", cancel_on_close)
    if case in ("cancel", "shutdown"):
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        resume = threading.Event()
        def blocked_write(*args):
            loop.call_soon_threadsafe(writing.set)
            assert resume.wait(5)
            if case == "shutdown":
                raise OSError("encoding failed during shutdown")
        monkeypatch.setattr(crops, "write_crop", blocked_write)
        worker = asyncio.create_task(generation_queue._process_job(job, "default"))
        try:
            await asyncio.wait_for(writing.wait(), 5)
            if case == "shutdown":
                worker.cancel()
            else:
                assert await generation_queue.cancel_job(job.id, "default")
        finally:
            resume.set()
        if case == "shutdown":
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            await worker
    else:
        await generation_queue._process_job(job, "default")

    assert calls == ([[str(source), str(source)]] if case in ("encoding", "readonly", "symlink_loop") else [])
    if case == "cancel_after_read":
        assert cancelled_after_read
    if case == "missing":
        assert "Start frame 999999 is no longer available" in (await generation_queue.get_job(job.id))["error"]
    assert not list(crops.cache_dir("default").glob("*.png"))


@pytest.mark.asyncio
async def test_shutdown_with_writer_outliving_worker_timeout(
    tmp_path, generation_queue, generation_db_session, test_provider, monkeypatch,
):
    loop = asyncio.get_running_loop()
    writing, finished = asyncio.Event(), asyncio.Event()
    resume = threading.Event()

    def blocked_write(source, shape, path):
        loop.call_soon_threadsafe(writing.set)
        assert resume.wait(10)
        path.write_bytes(b"written after workers stopped")

    # Observe completion of the actual thread function, even if its asyncio
    # future was cancelled during shutdown.
    to_thread = asyncio.to_thread

    async def observed_thread(func, *args):
        def observe():
            try:
                return func(*args)
            finally:
                if resume.is_set():
                    loop.call_soon_threadsafe(finished.set)
        return await to_thread(observe)

    monkeypatch.setattr(crops, "write_crop", blocked_write)
    source = tmp_path / "frame.png"
    Image.new("RGB", (32, 32)).save(source)
    async with generation_db_session() as session:
        media = await create_media_item(session, file_path=source)
        job = await create_generation_job(session, folder_path=str(tmp_path))
        job.parameters = json.dumps({"input_images": [media.id], "_start_frame_crop_shape": [16, 9]})
        await session.commit()

    monkeypatch.setattr(asyncio, "to_thread", observed_thread)
    worker = asyncio.create_task(generation_queue._process_job(job, "default"))
    generation_queue._worker_tasks.append(worker)
    try:
        await asyncio.wait_for(writing.wait(), 5)
        await asyncio.wait_for(generation_queue.stop_workers(), 5)
        assert worker.cancelled()
    finally:
        resume.set()
    await asyncio.wait_for(finished.wait(), 5)
    assert not list(crops.cache_dir("default").glob("*.png"))


@pytest.mark.asyncio
async def test_a_job_canceled_while_it_is_prepared_never_reaches_the_provider(
        generation_db_session, generation_queue, test_provider, tmp_path, monkeypatch):
    async with generation_db_session() as session:
        job = await create_generation_job(session, folder_path=str(tmp_path))
        job.parameters = json.dumps({"prompt": "no crop here"})
        await session.commit()
    calls = []

    async def execute(*, parameters, **kwargs):
        calls.append(parameters)
        yield ExecutionResult(success=False, error="fixture complete")

    real_lineage = generation_queue._resolve_lineage

    async def cancel_while_preparing(*args, **kwargs):
        # A Stop reaches the queue after the worker marked the job processing.
        assert await generation_queue.cancel_job(job.id, "default")
        return await real_lineage(*args, **kwargs)

    monkeypatch.setattr(test_provider, "execute", execute)
    monkeypatch.setattr(generation_queue, "_resolve_lineage", cancel_while_preparing)
    await generation_queue._process_job(job, "default")
    assert calls == []
    assert (await generation_queue.get_job(job.id))["status"] == "cancelled"
