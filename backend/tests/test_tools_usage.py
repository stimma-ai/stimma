"""GET /api/tools/usage: what this profile puts through its tools, for ranking tool lists."""

from datetime import datetime, timedelta

from database import GenerationJob, MediaLineage
from tests.helpers.media import create_media_item

UPSCALER = "stimma-cloud:upscaler"
EDITOR = "comfy:editor"


async def _run(session, tool_id, task_type, source, *, days_ago=0, owner="tool-x@@tab", relationship="derived"):
    output = await create_media_item(session, tool_id=tool_id)
    session.add(MediaLineage(media_id=output.id, source_media_id=source.id, task_type=task_type,
                             relationship_type=relationship))
    session.add(GenerationJob(
        status="completed", task_type=task_type, generator_type="test", generator_name="test", model_name="m",
        parameters="{}", folder_path="/tmp/out", tool_id=tool_id, generator_instance_id=owner,
        result_media_id=output.id, created_at=datetime.utcnow() - timedelta(days=days_ago),
    ))


async def test_usage_counts_each_source_once_by_kind_and_fades(generation_client, generation_db_session):
    async with generation_db_session() as session:
        still, other = await create_media_item(session), await create_media_item(session)
        clip = await create_media_item(session, file_format="mp4")
        # The same picture three times is one use, dated by the newest run.
        for days in (90, 30, 0):
            await _run(session, UPSCALER, "upscale-image", still, days_ago=days)
        await _run(session, UPSCALER, "upscale-image", other, days_ago=30)
        await _run(session, UPSCALER, "upscale-video", clip)
        await session.commit()

    response = await generation_client.get("/api/tools/usage")
    assert response.status_code == 200, response.text
    rows = {(r["tool_id"], r["task_type"], r["source"]): r["weight"] for r in response.json()}
    assert rows == {
        (UPSCALER, "upscale-image", "image"): 1.5,
        (UPSCALER, "upscale-video", "video"): 1.0,
    }


async def test_usage_reads_a_post_processed_run_from_its_own_output(generation_client, generation_db_session):
    tool = "test:post-processed"
    async with generation_db_session() as session:
        still = await create_media_item(session)
        first, final = await create_media_item(session), await create_media_item(session, file_format="mp4")
        session.add(MediaLineage(media_id=first.id, source_media_id=still.id, task_type="image-to-image"))
        session.add(MediaLineage(media_id=final.id, source_media_id=first.id, task_type="image-to-video"))
        for source in (first, final):
            session.add(GenerationJob(
                status="completed", task_type="image-to-image", generator_type="test", generator_name="test",
                model_name="m", parameters="{}", folder_path="/tmp/out", tool_id=tool,
                generator_instance_id="tool-x@@tab", result_media_id=source.id,
                result_media_ids=f"[{first.id}, {final.id}]",
            ))
        await session.commit()

    rows = [r for r in (await generation_client.get("/api/tools/usage")).json() if r["tool_id"] == tool]
    assert [(r["source"], r["weight"]) for r in rows] == [("image", 1.0)]


async def test_usage_is_the_persons_own_runs_on_their_sources(generation_client, generation_db_session):
    async with generation_db_session() as session:
        still = await create_media_item(session)
        await _run(session, EDITOR, "image-to-image", still, owner="chat-12")
        # A remix borrows the picture's settings; the picture isn't an input.
        await _run(session, EDITOR, "text-to-image", still, relationship="inspired")
        await session.commit()

    rows = (await generation_client.get("/api/tools/usage")).json()
    assert not [r for r in rows if r["tool_id"] == EDITOR]
