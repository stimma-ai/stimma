"""The queue plans fixed-size image jobs from the user's target and the frame:
trim or pad the frame to a native size, crop the output back, never resample it."""
import json
from pathlib import Path

import pytest
from PIL import Image

import start_frame_crops as crops
from database import GenerationJob, MediaItem
from providers.base import ExecutionResult
from tests.helpers.media import create_media_item

TOOL = "text-to-image:test-model"
# A small fixed list: square, 3:2, 16:9 (both orientations) at two tiers.
SIZES = [
    [512, 512], [612, 408], [408, 612], [672, 378], [378, 672],
    [1024, 1024], [1224, 816], [816, 1224], [1344, 756], [756, 1344],
]


# Set "size" to make the fake model answer at a size it wasn't asked for.
_ANSWER = {}


@pytest.fixture
def sized_tool(test_provider, monkeypatch):
    descriptor = test_provider._descriptors[TOOL]
    monkeypatch.setattr(descriptor, "parameter_schema", {"type": "object", "properties": {
        "prompt": {"type": "string"},
        "input_images": {"type": "array", "items": {"type": "string"}},
        "width": {"type": "integer", "default": 512, "x-allowed-dimensions": SIZES},
        "height": {"type": "integer", "default": 512},
    }})
    calls = []

    async def execute(*, parameters, request_id, output_path, **kwargs):
        """A model that answers at exactly the size it was asked for, and
        records what it received (copied, since prepared files are temporary)."""
        call = {"parameters": dict(parameters)}
        images = parameters.get("input_images") or []
        if images:
            with Image.open(images[0]) as frame:
                call["frame"] = frame.copy()
                call["frame_path"] = Path(images[0])
        calls.append(call)
        size = _ANSWER.get("size") or (parameters["width"], parameters["height"])
        out = Image.new("RGB", size, "white")
        out.paste((255, 0, 0), (0, 0, size[0], 1))  # red top row marks the canvas edge
        out.save(output_path)
        yield ExecutionResult(success=True, metadata={})

    monkeypatch.setattr(test_provider, "execute", execute)
    _ANSWER.clear()
    yield calls
    _ANSWER.clear()


async def _run(queue, session_maker, params, task_type="image-to-image"):
    job_id = await queue.submit_job(
        generator_name="test", model_name="test-model", folder_path="", task_type=task_type,
        tool_id=f"test:{TOOL}", parameters=params)
    async with session_maker() as session:
        job = await session.get(GenerationJob, job_id)
    await queue._process_job(job, "default")
    await queue._await_finalizers()
    finished = await queue.get_job(job_id)
    assert finished["status"] == "completed", finished.get("error")
    async with session_maker() as session:
        item = await session.get(MediaItem, finished["result_media_id"])
    with Image.open(item.file_path) as out:
        size = out.size
        top_left = out.getpixel((0, 0))
    recorded = json.loads(item.generation_metadata)["parameters"]
    return item, size, top_left, recorded


async def _frame(tmp_path, session_maker, size, name="frame.png"):
    path = tmp_path / name
    im = Image.new("RGB", size, (0, 0, 255))
    im.paste((0, 255, 0), (0, 0, size[0], 4))  # green top rows
    im.save(path)
    async with session_maker() as session:
        media = await create_media_item(session, file_path=path, width=size[0], height=size[1],
                                        materialize_asset=True)
    return media


@pytest.mark.asyncio
async def test_frame_is_trimmed_and_resized_and_the_output_used_as_is(
        tmp_path, generation_queue, generation_db_session, sized_tool):
    media = await _frame(tmp_path, generation_db_session, (1236, 800))  # ~3:2, a sliver wide
    item, size, top_left, recorded = await _run(generation_queue, generation_db_session, {
        "prompt": "x", "input_images": [media.id], "input_media_ids": [media.id],
        "width": 1224, "height": 816, "_size_request": {"target": [1224, 793], "frame": True}})
    call = sized_tool[-1]
    assert (call["parameters"]["width"], call["parameters"]["height"]) == (1224, 816)
    assert "_size_request" not in call["parameters"]
    assert call["frame"].size == (1224, 816)
    assert call["frame_path"].parent == crops.cache_dir("default")
    assert not call["frame_path"].exists()  # attempt-owned, gone after the run
    assert size == (1224, 816) and (item.width, item.height) == size
    assert top_left == (255, 0, 0)  # not cropped
    assert (recorded["width"], recorded["height"]) == size
    assert "_size_request" not in recorded


@pytest.mark.asyncio
async def test_frame_too_far_from_any_shape_is_padded_and_the_output_cropped_back(
        tmp_path, generation_queue, generation_db_session, sized_tool):
    media = await _frame(tmp_path, generation_db_session, (900, 300))  # 3:1, the list tops out at 16:9
    item, size, top_left, recorded = await _run(generation_queue, generation_db_session, {
        "prompt": "x", "input_images": [media.id], "input_media_ids": [media.id],
        "width": 1344, "height": 756, "_size_request": {"target": [1746, 582], "frame": True}})
    call = sized_tool[-1]
    assert (call["parameters"]["width"], call["parameters"]["height"]) == (1344, 756)
    frame = call["frame"]
    assert frame.size == (1344, 756)
    # The content sits centered; the padding repeats the edge pixels.
    r, g, b = frame.getpixel((10, 0))
    assert g > 200 and b < 60  # the green top edge, repeated upward
    assert frame.getpixel((10, 755)) == (0, 0, 255)
    assert size == (1344, 448) and (item.width, item.height) == size
    assert top_left == (255, 255, 255)  # the canvas edge was cropped away
    assert (recorded["width"], recorded["height"]) == size


@pytest.mark.asyncio
async def test_without_a_frame_the_output_is_cropped_to_the_target_shape(
        tmp_path, generation_queue, generation_db_session, sized_tool):
    ref = await _frame(tmp_path, generation_db_session, (300, 300), name="ref.png")
    item, size, top_left, recorded = await _run(generation_queue, generation_db_session, {
        "prompt": "x", "input_images": [ref.id], "input_media_ids": [ref.id],
        "width": 1224, "height": 816, "_size_request": {"target": [1200, 750], "frame": False}})
    call = sized_tool[-1]
    # The reference goes out untouched; the native pair is requested.
    assert call["frame"].size == (300, 300)
    assert call["frame_path"].parent != crops.cache_dir("default")
    native = (call["parameters"]["width"], call["parameters"]["height"])
    assert list(native) in SIZES
    assert size != native and abs(size[0] / size[1] - 1.6) < 0.01
    assert (item.width, item.height) == size
    assert (recorded["width"], recorded["height"]) == size


@pytest.mark.asyncio
async def test_a_listed_target_runs_as_sent(generation_queue, generation_db_session, sized_tool):
    item, size, top_left, recorded = await _run(generation_queue, generation_db_session, {
        "prompt": "x", "width": 1344, "height": 756,
        "_size_request": {"target": [1344, 756], "frame": False}}, task_type="text-to-image")
    assert (sized_tool[-1]["parameters"]["width"], sized_tool[-1]["parameters"]["height"]) == (1344, 756)
    assert size == (1344, 756) and top_left == (255, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("target,answer", [
    ((1344, 756), (1360, 768)),   # listed target, no crop planned
    ((1200, 750), (1300, 870)),   # crop planned against another size
])
async def test_recorded_size_is_the_saved_file_when_the_model_answers_off_size(
        generation_queue, generation_db_session, sized_tool, target, answer):
    _ANSWER["size"] = answer
    item, size, _, recorded = await _run(generation_queue, generation_db_session, {
        "prompt": "x", "width": target[0], "height": target[1],
        "_size_request": {"target": list(target), "frame": False}}, task_type="text-to-image")
    assert (item.width, item.height) == size
    assert (recorded["width"], recorded["height"]) == size
