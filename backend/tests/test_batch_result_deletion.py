import json
from unittest.mock import AsyncMock

import pytest

from database import GenerationJob
from generation_queue import GenerationQueue
from tests.test_trash import create_trashable_media, wait_for_delete_operation


@pytest.mark.parametrize("index", [0, 1, 2])
async def test_delete_finished_batch_output(index, client, db_session, tmp_path):
    async with db_session() as session:
        outputs = [await create_trashable_media(session) for _ in range(3)]
        mid = outputs[index].id
        jobs = [
            GenerationJob(
                generator_type="local",
                generator_name="local",
                model_name="model",
                folder_path=str(tmp_path),
                batch_id=f"delete-output-{index}",
                status="completed" if i < 2 else "queued",
                batch_total=3 if i == 0 else None,
                result_media_id=outputs[i].id if i < 2 else None,
                result_media_ids=json.dumps([mid]) if i == index == 1 else None,
                parameters=json.dumps(
                    {
                        "_batch_presentation_only": True,
                        "prompt": "private",
                        **({"_batch_pending_settlement": True} if i == 0 and index != 2 else {}),
                    }
                ),
            )
            for i in range(3)
        ]
        session.add_all(jobs)
        await session.commit()
        removed_id, last_id = jobs[index].id, jobs[-1].id

    if index == 2:
        # A pre-upgrade queued child commits just before deletion.
        await GenerationQueue().cleanup_stale_jobs()
        async with db_session() as session:
            last = await session.get(GenerationJob, last_id)
            last.status = "completed"
            last.result_media_id = mid
            await session.commit()

    assert (await client.delete(f"/api/media/{mid}")).is_success
    response = await client.delete(f"/api/trash/{mid}")
    result = await wait_for_delete_operation(client, response.json()["operation"]["id"])
    assert result["status"] == "completed"

    async with db_session() as session:
        slot = await session.get(GenerationJob, removed_id)
        assert (
            slot.result_media_id
            is slot.result_media_ids
            is slot.result_asset_id
            is None
        )
        assert json.loads(slot.parameters) == {
            "_batch_presentation_only": True,
            "_scrubbed": True,
            **({"_batch_pending_settlement": True} if index == 0 else {}),
        }
        last = await session.get(GenerationJob, last_id)
        last.status = "completed"
        await session.commit()

    queue = GenerationQueue()
    queue._websocket_manager = AsyncMock()
    await queue._handle_batch_job_completion(
        last, outputs[2] if index == 2 else None, "default"
    )
    assert (
        queue._websocket_manager.broadcast.await_args_list[0].args[1]["result_media_id"]
        is None
    )
    await queue.cleanup_stale_jobs()
    events = [
        call.args[1]
        for call in queue._websocket_manager.broadcast.await_args_list
        if call.args[0] == "batch_completed"
    ]
    assert len(events) == 1
    assert (events[0]["completed"], events[0]["failed"], events[0]["total"]) == (
        3,
        0,
        3,
    )
    async with db_session() as session:
        assert await session.get(GenerationJob, removed_id) is None
        if index != 0:
            anchor = await session.get(GenerationJob, jobs[0].id)
            assert not json.loads(anchor.parameters)["_batch_pending_settlement"]
