"""Shared setup for the app-integration tests of videos built from clips.

Reuses the backend test app (``tests/conftest.py``): an isolated data directory
and database per module. Test modules import the fixtures they need from here.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests.conftest import (  # noqa: F401  (fixtures)
    client,
    db_session,
    delete_worker_test_lifetime,
    event_loop,
    fresh_plan_pacing,
    temp_appdata_dir,
    test_app,
)

PROGRAM = '''\
@production(width=320, height=180, fps=24, background="#000000")
def build(p):
    pace = p.number("pace", 1.0, min=0.5, max=2.0, label="Pace")
    p.card("intro", dur=0.5 * pace, color="#112233")
    p.text("title", "Hello", over=p.last, style="title")
    p.shot("a", "a")
    b = p.shot("b", "b", src=(0.0, 1.0), transition=("dissolve", 0.25))
    p.text("cap-b", "Second", over=b, style="caption")
'''

# Fails on purpose when its "boom" knob is turned on, on line 4.
FAILING_PROGRAM = '''\
@production(width=320, height=180, fps=24)
def build(p):
    if p.toggle("boom", False):
        raise ValueError("boom")
    p.shot("a", "a")
'''


def make_clip(path: Path, *, seconds: float = 2.0, color: str = "red", size: str = "320x180", audio: bool = True) -> Path:
    """A tiny H.264/AAC clip made with ffmpeg's built-in sources."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    cmd += (["-c:a", "aac", "-shortest"] if audio else ["-an"])
    cmd += ["-movflags", "+faststart", str(path)]
    subprocess.run(cmd, check=True)
    return path


async def clip_media(session, tmp_path: Path, name: str, **kwargs):
    """A clip on disk plus its media row."""
    from tests.helpers.media import create_media_item

    path = make_clip(tmp_path / f"{name}.mp4", **kwargs)
    return await create_media_item(
        session, file_path=path, file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        file_format="mp4", width=320, height=180, duration=kwargs.get("seconds", 2.0),
        file_size=path.stat().st_size,
    )


async def fake_render_timeline(timeline, *, media_paths, text_dir, out_path, timeout=900.0):
    """Stands in for the renderer: a gray mp4 of the timeline's size and length."""
    for item in (it for track in timeline.get("tracks") or [] for it in track.get("items") or []):
        if isinstance(item.get("media_id"), int):
            assert Path(media_paths[item["media_id"]]).is_file()
        if item.get("kind") == "text" and item.get("draw") == "doodla":
            assert item["frames"]["full"]  # planned; the real renderer draws what is missing
        elif item.get("kind") == "text":
            assert (Path(text_dir) / f"{item['image']['key']}.png").is_file()
    duration = max(float(timeline.get("duration") or 1.0), 0.2)
    w, h, fps = int(timeline["width"]), int(timeline["height"]), timeline.get("fps") or 24
    make_clip(Path(out_path), seconds=round(duration, 2), color="gray", size=f"{w}x{h}")
    return {"duration": duration, "width": w, "height": h, "fps": fps, "ms": 1}


@pytest.fixture
def fake_render(monkeypatch):
    """Route rendering through ``fake_render_timeline`` (the real renderer may not exist yet)."""
    import productions

    try:
        from productions import render
    except ImportError:
        render = types.ModuleType("productions.render")

        class ProductionRenderError(Exception):
            pass

        render.ProductionRenderError = ProductionRenderError
        render.render_timeline = fake_render_timeline
        monkeypatch.setitem(sys.modules, "productions.render", render)
        monkeypatch.setattr(productions, "render", render, raising=False)
        return render
    monkeypatch.setattr(render, "render_timeline", fake_render_timeline)
    return render


def has_real_renderer() -> bool:
    try:
        from productions import render  # noqa: F401
    except ImportError:
        return False
    return hasattr(render, "render_timeline")


@pytest.fixture
async def switch_on(db_session):
    from database import UserPreference
    from productions.switch import SWITCH_KEY

    async with db_session() as session:
        row = await session.get(UserPreference, SWITCH_KEY)
        if row is None:
            session.add(UserPreference(key=SWITCH_KEY, value=json.dumps({"enabled": True})))
        else:
            row.value = json.dumps({"enabled": True})
        await session.commit()
    yield
    async with db_session() as session:
        row = await session.get(UserPreference, SWITCH_KEY)
        if row is not None:
            await session.delete(row)
            await session.commit()


@pytest.fixture
def productions_routes(test_app):
    """The ``/api/productions`` router on the shared test app (main.py registers it in the real app)."""
    from productions.routes import router

    if not any(getattr(r, "path", "").startswith("/api/productions/") for r in test_app.routes):
        test_app.include_router(router)
    return test_app


async def make_video(session, tmp_path: Path, *, program: str = PROGRAM, name: str = "video",
                     edits=None, asset: bool = True, slots=None):
    """A saved video: takes in slots a and b, the program run, an mp4 with the sidecar, an asset."""
    from asset_service import create_asset_from_media
    from productions import bundle as B, runner
    from storage_service import stage_managed_media
    from tests.helpers.media import create_media_item

    if slots is None:
        a = await clip_media(session, tmp_path, f"{name}-a", color="red")
        b = await clip_media(session, tmp_path, f"{name}-b", color="blue")
        slots = {"a": await B.add_takes(None, [(a, None, None)]), "b": await B.add_takes(None, [(b, "Blue", None)])}
    timeline = await runner.run_program(program_source=program, slots=slots, edits=B.normalize_edits(edits))
    out = make_clip(tmp_path / f"{name}.mp4", seconds=1.0, color="gray")
    media = await create_media_item(
        session, file_path=out, file_hash=hashlib.sha256(out.read_bytes()).hexdigest(),
        file_format="mp4", width=320, height=180, duration=1.0, file_size=out.stat().st_size,
    )
    await stage_managed_media(session, media=media, profile_id="default")
    await B.attach_production_source(
        session, media=media, profile_id="default", program_source=program, filename="video.py",
        meta={"width": 320, "height": 180, "fps": 24}, edits=edits, slots=slots, timeline=timeline,
    )
    asset_id = None
    if asset:
        asset_id = (await create_asset_from_media(session, media_id=media.id, title="Video")).id
    await session.commit()
    return media.id, asset_id, slots, timeline
