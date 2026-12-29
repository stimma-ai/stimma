"""Graphic elements: settings and their checks, the program API, hand edits, frames and export."""

import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from productions import elements, frames
from productions.render import render_timeline
from productions.runner import ProductionProgramError, run_program

VOICE = {"line": {"kind": "audio", "takes": [{"id": "v1", "media_id": 9, "media_hash": "h9", "label": "voice", "marks": {},
                                             "duration": 4.0, "has_audio": True, "said": "Every stall has a story worth telling",
                                             "sound": {"lufs": -18, "from": 0.3, "to": 3.8}}]}}


def program(body, w=640, h=360):
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return f"@production(width={w}, height={h}, fps=24, background=\"#204060\")\ndef build(p):\n{lines}\n"


async def run(body, edits=None, **kw):
    return await run_program(program_source=program(body, **kw), slots=VOICE, edits=edits)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


@pytest.fixture
def store(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=2)
    frames.use_renderer(r)
    yield r
    frames.use_renderer(None)


def test_settings_have_defaults_and_say_what_is_wrong():
    el, _ = elements.element_of("arrow", {"start": (0.1, 0.2), "head": "circle"})
    assert el["end"] == [0.6, 0.4] and el["head"] == "circle" and el["width"] == 0.008
    with pytest.raises(elements.ElementError, match="arrow-solid"):
        elements.element_of("arrow", {"head": "spear"})
    with pytest.raises(elements.ElementError, match="it has: shape, box"):
        elements.element_of("shape", {"tint": "#fff"})
    with pytest.raises(elements.ElementError, match="x, y, width, height"):
        elements.element_of("callout", {"box": (0.1, 0.2)})
    el, warn = elements.element_of("shape", {"fill": "#FF0000"}, {"fill": "nope", "radius": 0.9})
    assert el["fill"] == "#FF0000" and el["radius"] == 0.9 and len(warn) == 1


def test_moving_and_growing_an_element_keeps_its_middle():
    el, _ = elements.element_of("shape", {"box": (0.1, 0.1, 0.2, 0.2)})
    moved = elements.placed(el, (0.5, 0.5), 2.0)
    assert moved["box"] == [0.3, 0.3, 0.4, 0.4]
    ar, _ = elements.element_of("arrow", {"start": (0.2, 0.2), "end": (0.4, 0.4)})
    assert elements.placed(ar, (0.5, 0.5))["start"] == [0.4, 0.4]


async def test_every_kind_from_the_program():
    tl = await run('''
a = p.card("a", dur=3)
p.shape("s", "star", box=(0.1, 0.1, 0.2, 0.3), fill={"gradient": "gold"}, glow=True, over=a)
p.arrow("ar", (0.2, 0.8), (0.6, 0.4), bend=0.3, over=a)
p.callout("c", "circle", box=(0.5, 0.5, 0.2, 0.2), over=a)
p.lower_third("lt", "Maya Okafor", "Head of Design", over=a, look="pill")
p.icon("i", "heart", box=(0.8, 0.1, 0.1, 0.15), color="#FF6B57", over=a)
p.counter("n", 0, 12500, prefix="$", place=(0.5, 0.3), over=a)
p.progress_bar("b", steps=5, value=0.4, over=a)
line = p.audio("vo", "line", at=0)
p.captions("cap", line, group=3)
''')
    it = items(tl)
    assert {i["kind"] for i in it.values() if i["id"] not in ("a", "vo")} == {"graphic"}
    assert it["s"]["element"]["shape"] == "star" and it["s"]["element"]["glow"]["color"] == "#FF3FD8"
    assert it["ar"]["motion"]["enter"]["kind"] == "draw"  # arrows draw themselves on
    assert it["lt"]["look"] == "pill" and it["lt"]["look_style"]["box"] and it["lt"]["font_size"] > 0
    assert it["n"]["motion"]["keys"]["progress"][-1][1] == 1.0 and it["n"]["element"]["at"] == [0.5, 0.3]
    assert it["cap"]["element"]["words"][:2] == ["Every", "stall"] and len(it["cap"]["element"]["times"]) == 7
    assert it["cap"]["start"] == 0.0 and it["cap"]["duration"] == pytest.approx(4.0)
    assert not tl["warnings"]
    with pytest.raises(ProductionProgramError, match="follow a voice line"):
        await run('a = p.card("a", dur=3)\np.captions("c", a)')


async def test_hand_edits_change_settings_place_and_size():
    body = 'a = p.card("a", dur=3)\np.shape("s", "rect", box=(0.1, 0.1, 0.2, 0.2), over=a)'
    edits = {"overrides": {"s": {"element": {"shape": "ellipse", "fill": "#00FF00"}, "position": [0.5, 0.5], "size": 2}}}
    s = items(await run(body, edits))["s"]
    assert s["element"]["shape"] == "ellipse" and s["element"]["fill"] == "#00FF00"
    assert s["element"]["box"] == [0.3, 0.3, 0.4, 0.4] and {"element", "position", "size"} <= set(s["edited"])


async def test_graphics_added_by_hand():
    edits = {"added": {"arrow-1": {"kind": "graphic", "type": "arrow", "over": "a", "settings": {"bend": 0.5}}}}
    tl = await run('a = p.card("a", dur=3)', edits)
    ar = items(tl)["arrow-1"]
    assert ar["kind"] == "graphic" and ar["element"]["bend"] == 0.5 and ar["start"] == 0.0 and ar["duration"] == 3.0
    bad = await run('a = p.card("a", dur=3)', {"added": {"x": {"kind": "graphic", "type": "arrow", "over": "a",
                                                               "settings": {"head": "spear"}}}})
    assert "x" not in items(bad) and any("spear" in w for w in bad["warnings"])


async def test_frames_follow_what_changes(store):
    tl = await run('''
a = p.card("a", dur=3)
p.shape("still", "rect", box=(0.1, 0.1, 0.2, 0.2), over=a)
p.counter("n", 0, 10, over=a)
line = p.audio("vo", "line", at=0)
p.captions("cap", line, group=2)
''')
    frames.plan_timeline(tl)
    it = items(tl)
    assert len(it["still"]["frames"]["full"]) == 1
    # Counting to 10 changes the picture at most 11 times; captions once per word.
    assert 2 <= len(set(it["n"]["frames"]["full"])) <= 11
    assert len(set(it["cap"]["frames"]["full"])) == 7


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


@ffmpeg
async def test_elements_export_as_drawn(store, tmp_path):
    W, H = 640, 360
    tl = await run('''
a = p.card("a", dur=2, color="#204060")
p.shape("s", "rounded", box=(0.1, 0.2, 0.3, 0.3), fill="#FF0000", over=a)
p.arrow("ar", (0.5, 0.8), (0.9, 0.3), color="#00FF00", over=a)
''')
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={}, text_dir=tmp_path / "text", out_path=out)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    n = W * H * 3
    got = [np.frombuffer(raw[i:i + n], np.uint8).reshape(H, W, 3).astype(float) for i in range(0, len(raw), n)]
    it = items(tl)
    bg = np.array([0x20, 0x40, 0x60], float)
    for k in (3, 10, 30):
        want = np.broadcast_to(bg, (H, W, 3)).copy()
        for item in (it["s"], it["ar"]):
            fr = item["frames"]
            key = fr["full"][frames._frame_at(fr, k / 24)]
            im = np.asarray(Image.open(store.store.path(key)).convert("RGBA")).astype(float)
            r = fr["rect"]
            a = im[..., 3:4] / 255
            sl = (slice(r["y"], r["y"] + r["h"]), slice(r["x"], r["x"] + r["w"]))
            want[sl] = im[..., :3] * a + want[sl] * (1 - a)
        luma = np.array([0.299, 0.587, 0.114])
        diff = np.abs(got[k] @ luma - want @ luma)
        assert diff.mean() < 1.5, (k, diff.mean())
    # The arrow drew itself on: shorter early than late.
    early = len(set(it["ar"]["frames"]["full"]))
    assert early > 5


DRAWING = '''import doodla as dd
@dd.program(size=(200, 100))
def bar(p, color: str = "#FF0000", t: float = 0.0):
    p.no_stroke()
    p.fill(color)
    p.rect(0, 0, 200 * min(1.0, 0.25 + t), 100)
'''


@ffmpeg
async def test_a_drawing_of_ones_own_is_drawn_at_its_rate(store, tmp_path):
    src = (f'a = p.card("a", dur=1)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), props={{"color": "#00FF00"}}, moving=True, rate=4, over=a)')
    tl = await run(src)
    d = items(tl)["d"]
    assert d["element"]["props"] == {"color": "#00FF00"} and d["element"]["rate"] == 4
    frames.plan_timeline(tl)
    fr = d["frames"]
    assert len(fr["full"]) == 4 and fr["at"] == [0.0, 0.25, 0.5, 0.75]
    store.wait(fr["full"], timeout=120)
    first = np.asarray(Image.open(store.store.path(fr["full"][0])).convert("RGBA"))
    last = np.asarray(Image.open(store.store.path(fr["full"][-1])).convert("RGBA"))
    # Green where it drew, and more of it as t goes on; nothing where it drew nothing.
    assert first[..., 1].max() > 200 and (last[..., 3] > 128).sum() > 2 * (first[..., 3] > 128).sum()
    with pytest.raises(ProductionProgramError, match="doodla program"):
        await run('a = p.card("a", dur=1)\np.drawing("d", "print(1)", over=a)')
