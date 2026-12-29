"""Post-processing chain executor: filter-step execution, lineage recording,
media-type validation, pause-on-failure, and Retry."""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy import select

from database import GenerationJob, MediaItem, MediaLineage, PostProcessingChainRun
from postprocessing.executor import start_chain_for_job, CHAIN_INSTANCE_ID
from tests.helpers.media import create_media_item, generate_test_image


# generation_app owns a module-scoped queue, so tests and its worker tasks must
# share one module-scoped event loop. The fixture itself stays function-scoped
# so each test still starts and stops its workers independently.
pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(autouse=True, loop_scope="module")
async def queue_workers(generation_app):
    """Filter steps run as builtin tools through the generation queue, so
    these tests need live queue workers (other modules process jobs manually)."""
    queue = generation_app.state.generation_queue
    await queue.start_workers(num_workers=2)
    yield
    await queue.stop_workers()


def _fake_job(job_id=99001, instance_id="client-test"):
    return SimpleNamespace(id=job_id, project_id=None, generator_instance_id=instance_id)


async def _make_base_media(session_factory, tmp_dir: Path, name: str, size=(96, 64)):
    path = tmp_dir / name
    file_hash = generate_test_image(path, width=size[0], height=size[1], color=(120, 180, 90))
    async with session_factory() as session:
        media = await create_media_item(
            session,
            file_path=path,
            file_hash=file_hash,
            file_format="png",
            width=size[0],
            height=size[1],
        )
        await session.commit()
        return media


async def _wait_for_run(session_factory, run_id: int, statuses=("completed", "paused", "failed"), timeout=15.0):
    run = None
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        async with session_factory() as session:
            result = await session.execute(
                select(PostProcessingChainRun).where(PostProcessingChainRun.id == run_id)
            )
            run = result.scalar_one_or_none()
        if run and run.status in statuses:
            return run
        await asyncio.sleep(0.05)
    raise TimeoutError(f"Chain run {run_id} did not reach {statuses} in {timeout}s (status={run.status if run else 'missing'})")


class TestChainExecutorFilters:
    async def test_filter_chain_runs_to_completion(self, generation_app, generation_client, generation_db_session, mock_ws, tmp_path):
        base = await _make_base_media(generation_db_session, tmp_path, "chain_base.png")

        steps = [
            {"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 48}},
            {"kind": "filter", "filter_id": "filter", "settings": {"filter": "mono"}},
        ]
        run_id = await start_chain_for_job(
            job=_fake_job(),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        assert run_id is not None

        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"
        assert run.final_media_id and run.final_media_id != base.id

        step_results = json.loads(run.step_results)
        assert [r["status"] for r in step_results] == ["done", "done"]
        assert all(r.get("media_id") for r in step_results)
        assert all(r.get("duration_ms") is not None for r in step_results)

        # Final media: mono (grayscale) and resized to 48px long edge
        async with generation_db_session() as session:
            result = await session.execute(
                select(MediaItem).where(MediaItem.id == run.final_media_id)
            )
            final = result.scalar_one()
        with Image.open(final.file_path) as img:
            assert max(img.size) == 48
            rgb = img.convert("RGB")
            r, g, b = rgb.getpixel((10, 10))
            assert r == g == b  # mono filter output is gray

        # Lineage: final derives from the intermediate, intermediate from base
        intermediate_id = step_results[0]["media_id"]
        async with generation_db_session() as session:
            result = await session.execute(
                select(MediaLineage.source_media_id).where(MediaLineage.media_id == run.final_media_id)
            )
            assert [row[0] for row in result.fetchall()] == [intermediate_id]
            result = await session.execute(
                select(MediaLineage.source_media_id).where(MediaLineage.media_id == intermediate_id)
            )
            assert [row[0] for row in result.fetchall()] == [base.id]

        # The chain record rides each filter output's generation_metadata so
        # Remix from any chained image restores the chain.
        meta = json.loads(final.generation_metadata)
        assert meta["parameters"]["post_processing_chain"] == steps
        assert meta["task_type"] == "filter"
        # Filters are ordinary builtin catalog tools — recorded like any tool
        # invocation, never attributed to the image editor.
        assert "image-editor" not in (final.generation_metadata or "")
        assert meta.get("tool_id") == "builtin:filter"
        assert meta["parameters"].get("filter") == "mono"
        # Only the direct parent is stored. Readers still see the whole chain.
        assert [e["media_id"] for e in meta["lineage_trace"]] == [intermediate_id]
        detail = await generation_client.get(f"/api/media/{final.id}")
        assert detail.status_code == 200, detail.text
        history = json.loads(detail.json()["generation_metadata"])["lineage_trace"]
        assert [e["media_id"] for e in history] == [base.id, intermediate_id]

    async def test_final_media_generation_time_includes_full_chain(self, generation_app, generation_db_session, mock_ws, tmp_path):
        # The result-tile duration must reflect base generation + every
        # executed post-processing step, not just the last step's own
        # (typically tiny) compute time.
        base_generation_time = 4.75
        base = await _make_base_media(generation_db_session, tmp_path, "chain_duration_base.png")
        async with generation_db_session() as session:
            result = await session.execute(select(MediaItem).where(MediaItem.id == base.id))
            media = result.scalar_one()
            media.generation_metadata = json.dumps({"parameters": {"generation_time": base_generation_time}})
            await session.commit()

        steps = [
            {"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 48}},
            {"kind": "filter", "filter_id": "filter", "settings": {"filter": "mono"}},
        ]
        run_id = await start_chain_for_job(
            job=_fake_job(),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"

        step_results = json.loads(run.step_results)
        steps_total_seconds = sum(
            r["duration_ms"] for r in step_results if r["status"] == "done"
        ) / 1000.0

        async with generation_db_session() as session:
            result = await session.execute(select(MediaItem).where(MediaItem.id == run.final_media_id))
            final = result.scalar_one()
        total = json.loads(final.generation_metadata)["parameters"]["generation_time"]

        assert total >= base_generation_time
        assert total == pytest.approx(base_generation_time + steps_total_seconds, abs=0.05)

    async def test_completed_chain_points_base_job_at_final_media(self, generation_app, generation_db_session, mock_ws, tmp_path):
        # The base job IS the result-strip item: when its chain completes, the
        # job's result_media_id becomes the chain's final output.
        base = await _make_base_media(generation_db_session, tmp_path, "chain_jobptr.png")

        async with generation_db_session() as session:
            job = GenerationJob(
                status="completed",
                task_type="text-to-image",
                generator_type="test",
                generator_name="test",
                model_name="Test Tool",
                parameters="{}",
                folder_path=str(tmp_path),
                generator_instance_id="client-test",
                result_media_id=base.id,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            job_id = job.id

        steps = [{"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 32}}]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=job_id),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"
        assert run.final_media_id != base.id

        async with generation_db_session() as session:
            assert (await session.get(GenerationJob, job_id)).result_media_id == run.final_media_id

    async def test_incompatible_step_is_skipped_not_failed(self, generation_app, generation_db_session, mock_ws, tmp_path):
        base = await _make_base_media(generation_db_session, tmp_path, "chain_skip.png")

        # upscale-video needs a video input; chain output is an image → skip + flag
        steps = [
            {"kind": "tool", "tool_id": "test:upscale-video", "task_type": "upscale-video", "settings": {}},
            {"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 32}},
        ]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=99002),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"
        step_results = json.loads(run.step_results)
        assert step_results[0]["status"] == "skipped_incompatible"
        assert step_results[1]["status"] == "done"
        assert run.final_media_id == step_results[1]["media_id"]

        # Lineage records only steps that actually ran — the skipped step
        # never happened and must not show up in the recorded chain.
        async with generation_db_session() as session:
            result = await session.execute(
                select(MediaItem).where(MediaItem.id == run.final_media_id)
            )
            final = result.scalar_one()
        meta = json.loads(final.generation_metadata)
        assert meta["parameters"]["post_processing_chain"] == [steps[1]]

    async def test_video_only_filter_is_skipped_on_image_chain(self, generation_app, generation_db_session, mock_ws, tmp_path):
        """reverse (accepts=['video']) is the first filter with a narrowed
        accepts set — assert it hits the same skip path as an incompatible
        tool step (test_incompatible_step_is_skipped_not_failed above), not a
        crash, when the chain's running media type is a still image."""
        base = await _make_base_media(generation_db_session, tmp_path, "chain_reverse_skip.png")

        steps = [
            {"kind": "filter", "filter_id": "reverse", "settings": {}},
            {"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 32}},
        ]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=99003),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"
        step_results = json.loads(run.step_results)
        assert step_results[0]["status"] == "skipped_incompatible"
        assert step_results[1]["status"] == "done"
        assert run.final_media_id == step_results[1]["media_id"]

    async def test_failure_pauses_and_keeps_last_good(self, generation_app, generation_db_session, mock_ws, tmp_path):
        base = await _make_base_media(generation_db_session, tmp_path, "chain_fail.png")

        steps = [
            {"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 40}},
            {"kind": "filter", "filter_id": "filter", "settings": {"filter": "not-a-filter"}},
        ]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=99003),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "paused"
        assert run.error
        assert run.step_index == 1

        step_results = json.loads(run.step_results)
        assert step_results[0]["status"] == "done"
        assert step_results[1]["status"] == "failed"
        # Last good media is the step-0 output, not the base
        assert run.last_good_media_id == step_results[0]["media_id"]

    async def test_retry_resumes_from_failed_step(self, generation_app, generation_client, generation_db_session, mock_ws, tmp_path):
        base = await _make_base_media(generation_db_session, tmp_path, "chain_retry.png")

        steps = [{"kind": "filter", "filter_id": "filter", "settings": {"filter": "not-a-filter"}}]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=99004),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "paused"

        resp = await generation_client.post(f"/api/postprocessing/runs/{run_id}/retry")
        assert resp.status_code == 200
        # Same broken step: the retry machinery re-runs it and pauses again.
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "paused"

    async def test_retry_completed_run_is_rejected(self, generation_app, generation_client, generation_db_session, mock_ws, tmp_path):
        base = await _make_base_media(generation_db_session, tmp_path, "chain_done.png")
        steps = [{"kind": "filter", "filter_id": "resize", "settings": {"long_edge": 32}}]
        run_id = await start_chain_for_job(
            job=_fake_job(job_id=99005),
            base_media_id=base.id,
            chain_steps=steps,
            profile_id="default",
            websocket_manager=mock_ws,
        )
        run = await _wait_for_run(generation_db_session, run_id)
        assert run.status == "completed"

        resp = await generation_client.post(f"/api/postprocessing/runs/{run_id}/retry")
        assert resp.status_code == 409

    async def test_late_progress_cannot_restore_a_deleted_step(self, generation_db_session, tmp_path):
        from database_registry import get_database_registry
        from delete_operations import _scrub_postprocessing_chain_runs
        from postprocessing.executor import _save_progress

        db = get_database_registry().get_database("default")
        base = await _make_base_media(generation_db_session, tmp_path, "base.png")
        middle = await _make_base_media(generation_db_session, tmp_path, "middle.png", (48, 32))
        final = await _make_base_media(generation_db_session, tmp_path, "final.png", (24, 16))
        stale = [{"status": "done", "media_id": middle.id}, {"status": "running"}]
        async with generation_db_session() as session:
            run = PostProcessingChainRun(
                job_id=9010, base_media_id=base.id, last_good_media_id=middle.id,
                chain="[{},{}]", step_count=2, step_index=1, step_results=json.dumps(stale),
            )
            session.add(run)
            await session.flush()
            await _scrub_postprocessing_chain_runs(session, {middle.id})
            await session.delete(middle)
            await session.commit()

        await _save_progress(db, run, 1, stale, "running", middle.id)
        async with generation_db_session() as session:
            saved = await session.get(PostProcessingChainRun, run.id)
            assert saved.last_good_media_id is None
            assert json.loads(saved.step_results)[0] == {"status": "done", "deleted": True}

        stale[1] = {"status": "done", "media_id": final.id}
        await _save_progress(db, run, 2, stale, "completed", final.id)
        async with generation_db_session() as session:
            saved = await session.get(PostProcessingChainRun, run.id)
            assert saved.final_media_id == saved.last_good_media_id == final.id
            assert json.loads(saved.step_results) == [{"status": "done", "deleted": True}, stale[1]]

    async def test_deleted_base_cannot_start_a_chain_or_overwrite_a_new_run(
        self, generation_db_session, monkeypatch, tmp_path,
    ):
        from database_registry import get_database_registry
        from delete_operations import _scrub_postprocessing_chain_runs
        from postprocessing import executor

        monkeypatch.setattr(executor, "_spawn", lambda *args: None)
        base = await _make_base_media(generation_db_session, tmp_path, "base.png")
        kept = await _make_base_media(generation_db_session, tmp_path, "kept.png", (40, 20))
        async with generation_db_session() as session:
            old = PostProcessingChainRun(job_id=9000, base_media_id=base.id, chain="[{}]", step_count=1)
            session.add(old)
            await session.flush()
            await _scrub_postprocessing_chain_runs(session, {base.id})
            await session.delete(base)
            await session.commit()
            # Chain IDs, unlike Media IDs, may be reused by SQLite.
            session.add(PostProcessingChainRun(id=old.id, job_id=9001, base_media_id=kept.id,
                                               chain="[{}]", step_count=1))
            await session.commit()

        db = get_database_registry().get_database("default")
        assert not await executor._save_progress(db, old, 0, [{"status": "failed"}], "paused", base.id)
        assert await start_chain_for_job(_fake_job(), base.id, [{}], "default", None) is None
        # A delayed task may not even have loaded its first step yet.
        from unittest.mock import AsyncMock
        dispatch = AsyncMock(return_value=kept.id)
        monkeypatch.setattr(executor, "_run_tool_step", dispatch)
        await executor._run_chain(old.id, "default", None, None, old.created_at)
        dispatch.assert_not_awaited()

    async def test_dismiss_discards_retry_data_even_if_progress_arrives_late(
        self, generation_app, generation_client, generation_db_session,
    ):
        from database_registry import get_database_registry
        from postprocessing.executor import _save_progress

        async with generation_db_session() as session:
            run = PostProcessingChainRun(
                job_id=9000, base_media_id=9001, last_good_media_id=9002,
                chain='[{"prompt":"discard"}]', step_count=1, status="paused",
                step_results='[{"error":"discard"}]', error="discard",
            )
            session.add(run)
            await session.commit()

        url = f"/api/postprocessing/runs/{run.id}"
        assert (await generation_client.delete(url)).status_code == 200
        await _save_progress(get_database_registry().get_database("default"), run, 0,
                             [{"error": "late"}], "paused", 9002, error="late")
        assert (await generation_client.get(url)).status_code == 404
        async with generation_db_session() as session:
            saved = await session.get(PostProcessingChainRun, run.id)
            assert saved.deleted_at and saved.chain == "[]"
            assert saved.step_results is None and saved.error is None
            assert saved.last_good_media_id is None

    async def test_runs_listing_endpoint(self, generation_app, generation_client, generation_db_session, mock_ws, tmp_path):
        resp = await generation_client.get("/api/postprocessing/runs?status=paused,running")
        assert resp.status_code == 200
        runs = resp.json()["runs"]
        assert all(r["status"] in ("paused", "running") for r in runs)


class TestChainPromptPipeline:
    """Chain-step prompts run the SAME generate-time pipeline as an interactive
    submit (prompt_pipeline.py — covered in depth by test_prompt_pipeline.py);
    these tests cover the executor's threading of it."""

    async def test_tool_step_sends_rewritten_prompt(self, generation_app, generation_db_session, monkeypatch):
        import agent.v2.tools.call_tool as call_tool_mod
        import postprocessing.executor as executor_mod

        seen = {}

        async def fake_execute_call_tool(**kwargs):
            seen["parameters"] = kwargs["parameters"]
            seen["prompt_processed"] = kwargs.get("prompt_processed")
            return {"media_id": 4242}

        async def fake_pipeline(db, prompt, prompt_options, tool_id, task_type, input_media_id,
                                parameters=None, profile_id=None, project_id=None):
            seen["prompt_options"] = prompt_options
            seen["profile_id"] = profile_id
            return prompt + " [ENHANCED]"

        monkeypatch.setattr(call_tool_mod, "execute_call_tool", fake_execute_call_tool)
        monkeypatch.setattr(executor_mod, "_apply_prompt_pipeline", fake_pipeline)

        step = {
            "kind": "tool",
            "tool_id": "test:i2i",
            "task_type": "image-to-image",
            "settings": {"prompt": "make it moody"},
            "promptOptions": {"autoImprove": {"enabled": True, "instructions": ""}},
        }
        media_id = await executor_mod._run_tool_step(
            SimpleNamespace(async_session_maker=generation_db_session),
            step,
            input_media_id=1,
            project_id=None,
            all_steps=[step],
            profile_id="default",
        )
        assert media_id == 4242
        assert seen["parameters"]["prompt"] == "make it moody [ENHANCED]"
        assert seen["prompt_processed"] is True  # not handled a second time
        assert seen["prompt_options"] == step["promptOptions"]
        assert seen["profile_id"] == "default"
        # promptOptions must never leak into the STP parameters.
        assert "promptOptions" not in seen["parameters"]

    async def test_pipeline_runs_even_without_prompt_options(self, generation_app, generation_db_session, monkeypatch):
        # Final processing (wildcards/comments/verbatim) applies to EVERY
        # chain-step prompt, exactly like an interactive submit.
        import agent.v2.tools.call_tool as call_tool_mod
        import postprocessing.executor as executor_mod

        seen = {}

        async def fake_execute_call_tool(**kwargs):
            seen["parameters"] = kwargs["parameters"]
            return {"media_id": 4243}

        monkeypatch.setattr(call_tool_mod, "execute_call_tool", fake_execute_call_tool)

        step = {
            "kind": "tool",
            "tool_id": "test:i2i",
            "task_type": "image-to-image",
            "settings": {"prompt": "# note to self\na [red] {dog|dog}"},
        }
        media_id = await executor_mod._run_tool_step(
            SimpleNamespace(async_session_maker=generation_db_session),
            step,
            input_media_id=1,
            project_id=None,
            all_steps=[step],
            profile_id="default",
        )
        assert media_id == 4243
        assert seen["parameters"]["prompt"] == "a red dog"


class TestChainStepResolutionAdaptation:
    """The executor mirrors ToolView's reference-image resolution behavior:
    when the step's input media becomes known, aspect-ratio tools follow it
    unless the step pinned aspect_ratio, and width/height tools follow the
    step's resolutionLock (auto/area/size)."""

    ASPECT_SCHEMA = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "input_images": {"type": "array"},
            "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1"], "default": "16:9"},
        },
    }
    WH_SCHEMA = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "input_images": {"type": "array"},
            "width": {"type": "integer", "default": 1280, "minimum": 256, "maximum": 2048, "x-step": 64},
            "height": {"type": "integer", "default": 720, "minimum": 256, "maximum": 2048, "x-step": 64},
        },
    }
    CONSTRAINED_SCHEMA = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "input_images": {"type": "array"},
            "width": {"type": "integer", "x-allowed-dimensions": [[1280, 720], [720, 1280], [960, 960]]},
            "height": {"type": "integer"},
        },
    }

    def _patch_tool(self, monkeypatch, schema):
        from providers.registry import ProviderRegistry

        descriptor = SimpleNamespace(
            parameter_schema=schema,
            model=None,
            model_vendor=None,
            task_type="image-to-video",
        )
        monkeypatch.setattr(
            ProviderRegistry, "get_instance",
            classmethod(lambda cls: SimpleNamespace(get_tool=lambda tool_id: (None, descriptor))),
        )

    async def _run_step(self, generation_db_session, monkeypatch, tmp_path, step):
        import agent.v2.tools.call_tool as call_tool_mod
        import postprocessing.executor as executor_mod

        seen = {}

        async def fake_execute_call_tool(**kwargs):
            seen.update(kwargs["parameters"])
            return {"media_id": 4244}

        monkeypatch.setattr(call_tool_mod, "execute_call_tool", fake_execute_call_tool)

        # Portrait input, already on a 64-grid.
        source = await _make_base_media(generation_db_session, tmp_path, "portrait.png", size=(640, 960))
        await executor_mod._run_tool_step(
            SimpleNamespace(async_session_maker=generation_db_session),
            step,
            input_media_id=source.id,
            project_id=None,
            all_steps=[step],
            profile_id="default",
        )
        return seen

    async def test_aspect_tool_follows_input_when_unset(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.ASPECT_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video", "settings": {}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert seen["aspect_ratio"] == "9:16"

    async def test_pinned_aspect_is_honored(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.ASPECT_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"aspect_ratio": "1:1"}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert seen["aspect_ratio"] == "1:1"

    async def test_wh_auto_adopts_input_dimensions(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {}, "resolutionLock": "auto"}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert (seen["width"], seen["height"]) == (640, 960)

    @pytest.mark.parametrize("lock", ["auto", "area"])
    async def test_prompt_writer_sees_the_adapted_canvas(self, generation_app, generation_db_session, monkeypatch,
                                                        tmp_path, lock):
        # An edit at resolution tells the writer the canvas: it must be the one the step
        # renders (adapted to the portrait input), not the landscape size saved with it.
        import postprocessing.executor as executor_mod

        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        told = {}

        async def fake_prompt_pipeline(db, *, prompt, parameters, **kwargs):
            told["dims"] = (parameters.get("width"), parameters.get("height"))
            return prompt

        monkeypatch.setattr(executor_mod, "_apply_prompt_pipeline", fake_prompt_pipeline)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-image", "resolutionLock": lock,
                "settings": {"prompt": "make it winter", "edit_at_resolution": True, "width": 1536, "height": 1024}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert told["dims"] == (seen["width"], seen["height"])
        assert seen["width"] < seen["height"]

    async def test_wh_lock_size_never_touched(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"width": 1280, "height": 704}, "resolutionLock": "size"}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert (seen["width"], seen["height"]) == (1280, 704)

    async def test_wh_lock_area_keeps_budget_matches_aspect(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"width": 1024, "height": 1024}, "resolutionLock": "area"}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        w, h = seen["width"], seen["height"]
        assert w % 64 == 0 and h % 64 == 0
        # Aspect follows the 2:3 portrait input; area stays near the 1MP budget.
        assert abs(w / h - 640 / 960) < 0.1
        assert abs(w * h - 1024 * 1024) / (1024 * 1024) < 0.15

    async def test_legacy_step_with_explicit_dims_is_pinned(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        # No resolutionLock (pre-feature step): saved dimensions were deliberate.
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"width": 1280, "height": 704}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert (seen["width"], seen["height"]) == (1280, 704)

    async def test_legacy_step_without_dims_adapts(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video", "settings": {}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert (seen["width"], seen["height"]) == (640, 960)

    async def test_seed_randomizes_unless_pinned(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        # Randomize re-checked after a seed was typed: the stale seed must not
        # be reused, and the UI flag must never reach STP parameters.
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"seed": 42, "randomizeSeed": True}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert "seed" not in seen
        assert "randomizeSeed" not in seen

    async def test_seed_pinned_when_randomize_off(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.WH_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {"seed": 42, "randomizeSeed": False}}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert seen["seed"] == 42
        assert "randomizeSeed" not in seen

    async def test_constrained_tool_snaps_to_allowed_pair(self, generation_app, generation_db_session, monkeypatch, tmp_path):
        self._patch_tool(monkeypatch, self.CONSTRAINED_SCHEMA)
        step = {"kind": "tool", "tool_id": "test:i2v", "task_type": "image-to-video",
                "settings": {}, "resolutionLock": "auto"}
        seen = await self._run_step(generation_db_session, monkeypatch, tmp_path, step)
        assert (seen["width"], seen["height"]) == (720, 1280)


async def test_concurrent_retries_spawn_one_chain(generation_app, generation_db_session, monkeypatch, tmp_path):
    """Two Retry clicks on one paused run must not start two chain tasks."""
    from postprocessing import executor

    base = await _make_base_media(generation_db_session, tmp_path, "chain_double_retry.png")
    async with generation_db_session() as session:
        run = PostProcessingChainRun(
            job_id=99100, base_media_id=base.id, chain=json.dumps([{"kind": "filter"}]),
            step_index=0, step_count=1, step_results=json.dumps([{"status": "failed"}]),
            status="paused", last_good_media_id=base.id,
        )
        session.add(run)
        await session.commit()
        run_id = run.id

    spawned = []
    monkeypatch.setattr(executor, "_spawn", lambda *args: spawned.append(args))
    results = await asyncio.gather(
        executor.retry_chain_run(run_id, "default", None),
        executor.retry_chain_run(run_id, "default", None),
    )
    assert sorted(results) == [False, True]
    assert len(spawned) == 1


async def test_chain_tasks_are_keyed_by_profile():
    """Equal run ids in two profiles are separate tasks; a finished task only
    removes its own entry."""
    from postprocessing import executor

    gate = asyncio.Event()

    async def fake_run(run_id, profile_id, *_):
        await gate.wait()

    original = executor._run_chain
    executor._run_chain = fake_run
    try:
        executor._spawn(7, "p1", None, None, datetime.utcnow())
        executor._spawn(7, "p2", None, None, datetime.utcnow())
        assert executor.cancel_chain_run(7, "p1") is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert ("p1", 7) not in executor._running_tasks
        assert ("p2", 7) in executor._running_tasks
    finally:
        executor._run_chain = original
        gate.set()
        await asyncio.sleep(0)
        executor._running_tasks.pop(("p2", 7), None)


@pytest.mark.parametrize("fails", [False, True])
async def test_chain_executes_original_step_and_saves_only_rewritten_history(
    generation_queue, generation_db_session, generation_client, test_provider, output_folder,
    monkeypatch, fails,
):
    from config import get_settings
    from prompt_rewrite import PromptRewrite
    from providers.base import ExecutionResult

    profile = get_settings().get_profile("default")
    monkeypatch.setattr(profile, "prompt_rewrite", PromptRewrite(replace=[("Frostberry", "traveler")]))
    execute = test_provider.execute
    sent = []

    async def capture(**kwargs):
        sent.append(kwargs["parameters"]["prompt"])
        # A config reload while the base image renders must not expose a step's prompt.
        profile.prompt_rewrite = None
        if fails and len(sent) == 2:
            yield ExecutionResult(success=False, error="Invalid Frostberry step")
            return
        async for event in execute(**kwargs):
            yield event

    monkeypatch.setattr(test_provider, "execute", capture)
    step = {"kind": "tool", "tool_id": "test:image-to-image:test-edit",
            "task_type": "image-to-image", "settings": {"prompt": "paint Frostberry"}}
    jid = await generation_queue.submit_job(
        generator_name="test", model_name="test-model", folder_path=output_folder,
        parameters={"prompt": "a portrait", "post_processing_chain": [step]},
        tool_id="test:text-to-image:test-model", backend_name="test",
    )
    async with asyncio.timeout(10):
        while True:
            async with generation_db_session() as session:
                run_id = await session.scalar(select(PostProcessingChainRun.id).where(
                    PostProcessingChainRun.job_id == jid
                ))
            if run_id:
                break
            await asyncio.sleep(0.05)
    run = await _wait_for_run(generation_db_session, run_id)
    assert sent == ["a portrait", "paint Frostberry"], run.error
    assert "Frostberry" not in str((run.chain, run.step_results, run.error))
    assert json.loads(run.chain)[0]["settings"]["prompt"] == "paint traveler"
    async with generation_db_session() as session:
        base = await session.get(MediaItem, run.base_media_id)
        assert "Frostberry" not in base.generation_metadata
        if fails:
            assert run.status == "paused"
            retry = await generation_client.post(f"/api/postprocessing/runs/{run_id}/retry")
            assert retry.status_code == 409
        else:
            assert run.status == "completed"
            assert "_requires_prompt" not in run.chain + run.step_results
            final = await session.get(MediaItem, run.final_media_id)
            assert "Frostberry" not in final.generation_metadata
            meta = json.loads(final.generation_metadata)
            assert meta["prompt"] == "paint traveler"
            assert meta["parameters"]["post_processing_chain"][0]["settings"]["prompt"] == meta["prompt"]
