"""The sandboxed program runner: limits, refusals and error lines."""

import os
import time

import pytest

from productions.runner import ProductionProgramError, run_program

SLOTS = {"a": {"kind": "clip", "takes": [{"id": "t1", "media_id": 1, "media_hash": "h", "label": "Take 1",
                                          "duration": 4.0, "width": 640, "height": 360, "fps": 24.0,
                                          "has_audio": False, "marks": {}}]}}

HEAD = "@production(width=640, height=360, fps=24)\ndef build(p):\n"


async def run(src, **kw):
    return await run_program(program_source=src, slots=SLOTS, **kw)


async def test_runs_fast_enough_for_hand_edits():
    body = "".join(f"    p.shot('s{i}', 'a', src=(0.1, 0.9))\n    p.text('t{i}', 'caption {i}', over=p.last)\n"
                   for i in range(15))
    await run(HEAD + body)  # warm the file cache
    started = time.perf_counter()
    for _ in range(3):
        tl = await run(HEAD + body)
    per_run = (time.perf_counter() - started) / 3
    assert sum(len(t["items"]) for t in tl["tracks"]) == 30
    assert per_run < 1.5, f"a 30-item run took {per_run * 1000:.0f} ms"


async def test_infinite_loop_is_stopped():
    started = time.perf_counter()
    with pytest.raises(ProductionProgramError) as e:
        await run(HEAD + "    while True:\n        pass\n", timeout=1.0)
    assert e.value.error_type == "TimeoutError"
    assert time.perf_counter() - started < 5.0


@pytest.mark.parametrize("line_src, error_type", [
    ("    import os\n", "ImportError"),
    ("    from subprocess import run\n", "ImportError"),
    ("    x = ().__class__.__bases__\n", "ProgramError"),
    ("    __import__('os')\n", "ProgramError"),
    ("    eval('1')\n", "ProgramError"),
])
async def test_forbidden_things_are_refused_with_their_line(line_src, error_type):
    with pytest.raises(ProductionProgramError) as e:
        await run(HEAD + "    p.shot('s', 'a')\n" + line_src)
    assert e.value.error_type == error_type
    assert e.value.line == 4


async def test_math_is_the_one_import():
    tl = await run("import math\n" + HEAD + "    p.card('c', dur=math.pi, color='#000000')\n")
    assert tl["duration"] == pytest.approx(3.125)  # pi seconds, on the 24 fps frame grid


async def test_syntax_error_reports_its_line():
    with pytest.raises(ProductionProgramError) as e:
        await run(HEAD + "    p.shot('s', 'a')\n    p.shot('t', 'a'\n")
    assert e.value.error_type == "SyntaxError"
    assert e.value.line in (4, 5)


async def test_missing_build_function():
    with pytest.raises(ProductionProgramError) as e:
        await run("x = 1\n")
    assert "@production" in e.value.message


async def test_no_files_from_the_program():
    with pytest.raises(ProductionProgramError) as e:
        await run(HEAD + "    open('x.txt', 'w')\n")
    assert e.value.line == 3


@pytest.mark.skipif(os.name != "posix", reason="memory limits are POSIX rlimits")
async def test_memory_hog_is_stopped():
    with pytest.raises(ProductionProgramError) as e:
        await run(HEAD + "    x = [0] * (10 ** 10)\n")
    assert e.value.error_type in ("MemoryError", "LimitError", "OverflowError")
