"""Run MCP through the SDK, permission gate and generation queue with the app's test provider."""

import asyncio
import uuid

import pytest

from tests.test_mcp_creative import call, write
from tests.test_mcp_server import (
    body, mcp_app, mcp_http, product_image_bytes, product_upload, rpc, wait_job,  # noqa: F401
)


@pytest.fixture(scope="module")
def test_app(generation_app):
    return generation_app


async def tool(client, name):
    found = await call(client, "tools_search", query=name)
    row = next(t for t in found["items"] if t["tool_id"] == name)
    info = await call(client, "tools_inspect", tool_ref=row["tool_ref"])
    return dict(tool_ref=info["tool_ref"], schema_version=info["schema_version"], task_type=info["task_types"][0])


async def test_queued_generation_advances_one_version_and_chains_video(mcp_http, generation_queue):
    image = await product_upload(mcp_http, product_image_bytes("green"))
    edit = await tool(mcp_http, "test:image-to-image:test-edit")
    animate = await tool(mcp_http, "test:image-to-video:test-i2v")
    transform = await tool(mcp_http, "test:video-to-video:test-v2v")
    project = (await write(mcp_http, "projects_update", action="create", name="Motion"))["project_ref"]
    inputs = dict(parameters={"prompt": "Blue", "input_images": [image["asset_ref"]]}, enhance_prompt=False,
                  target_asset_ref=image["asset_ref"], expected_current_revision=image["revision_ref"],
                  note="Change the background", project_ref=project)
    invalid = await rpc(mcp_http, "tools_run", {**edit, **inputs, "task_type": "unknown", "request_key": uuid.uuid4().hex})
    assert invalid["isError"] and body(invalid)["code"] == "invalid_arguments"
    await generation_queue.start_workers(num_workers=1)
    try:
        async with asyncio.timeout(30):
            saved = await wait_job(mcp_http, await write(mcp_http, "tools_run", **edit, **inputs))
            assert saved["state"] == "succeeded", saved
            output = saved["result"]["items"][0]["output"]
            assert output["asset_ref"] == image["asset_ref"]
            assert output["revision_ref"] != image["revision_ref"]
            versions = await call(mcp_http, "content_get", action="revisions", ref=image["asset_ref"])
            assert versions["current_revision_ref"] == output["revision_ref"]
            assert [v["number"] for v in versions["revisions"]] == [2, 1]
            assert versions["revisions"][0]["note"] == inputs["note"]
            assert (await call(mcp_http, "assets_query", project_ref=project))["total"] == 1
            stale = await rpc(mcp_http, "tools_run", {**edit, **inputs, "request_key": uuid.uuid4().hex})
            assert stale["isError"] and body(stale)["code"] == "revision_conflict"
            video = await wait_job(mcp_http, await write(mcp_http, "tools_run", **animate,
                parameters={"input_images": [output["revision_ref"]]}, enhance_prompt=False,
                chain=[{**transform, "input_from_previous": "input_videos", "parameters": {"prompt": "Clouds"}}]))
            assert video["state"] == "succeeded", video
            assert len(video["result"]["items"]) == 2
            first, last = [row["output"] for row in video["result"]["items"]]
            assert first["revision_ref"].startswith("revision:") and last["revision_ref"].startswith("revision:")
            for item in (first, last):
                detail = await call(mcp_http, "content_get", ref=item["asset_ref"])
                assert detail["format"] == "mp4"
            lineage = await call(mcp_http, "lineage_get", media_ref=last["media_ref"])
            assert lineage["focus_media_ref"] == last["media_ref"]
            assert any(edge["source_ref"] == first["media_ref"] for edge in lineage["edges"])
    finally:
        await generation_queue.stop_workers()


async def test_generation_keeps_a_separate_result_if_the_target_changes(mcp_http, generation_queue, monkeypatch):
    from agent.v2.code_runtime import StimmaSDK

    original = await product_upload(mcp_http, product_image_bytes("orange"))
    edit = await tool(mcp_http, "test:image-to-image:test-edit")
    guard = dict(target_asset_ref=original["asset_ref"], expected_current_revision=original["revision_ref"])
    ready, resume = asyncio.Event(), asyncio.Event()
    dispatch = StimmaSDK._dispatch_tool

    async def pause_result(self, *args, **kwargs):
        result = await dispatch(self, *args, **kwargs)
        ready.set()
        await resume.wait()
        return result

    monkeypatch.setattr(StimmaSDK, "_dispatch_tool", pause_result)
    await generation_queue.start_workers(num_workers=1)
    try:
        async with asyncio.timeout(30):
            generation = await write(mcp_http, "tools_run", **edit, **guard, enhance_prompt=False,
                parameters={"input_images": [original["asset_ref"]], "prompt": "Draw clouds"})
            await ready.wait()
            other = await write(mcp_http, "content_update", format="image", **guard,
                                source_ref=original["asset_ref"], transforms=[{"action": "flip_horizontal"}])
            while other["state"] in ("queued", "running"):
                await asyncio.sleep(0.02)
                other = await call(mcp_http, "jobs_get", job_ref=other["job_ref"])
            assert other["state"] == "succeeded", other
            resume.set()
            saved = await wait_job(mcp_http, generation)
            assert saved["state"] == "succeeded", saved
            output = saved["result"]["items"][0]["output"]
            assert output["asset_ref"] != original["asset_ref"] and "new asset" in output["warning"]
            kept = await call(mcp_http, "content_get", ref=output["asset_ref"])
            assert kept["revision_ref"] == output["revision_ref"]
            current = await call(mcp_http, "content_get", ref=original["asset_ref"])
            assert current["revision_ref"] == other["result"]["revision_ref"]
    finally:
        resume.set()
        await generation_queue.stop_workers()
