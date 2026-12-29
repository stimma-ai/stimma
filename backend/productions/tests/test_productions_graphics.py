"""Drawn video graphics: styles and looks, the program API, frame keys, the frame cache and export parity."""

import shutil
import subprocess
import time

import numpy as np
import pytest
from PIL import Image

from productions import frames, graphics, looks
from productions.program import RULES
from productions.render import render_timeline
from productions.runner import ProductionProgramError, run_program

W, H, FPS = 320, 180, 24
SLOTS = {"a": {"kind": "still", "takes": [{"id": "a1", "media_id": 1, "media_hash": "h1", "label": "a", "marks": {},
                                           "duration": None, "width": 320, "height": 180, "fps": None,
                                           "has_audio": False}]}}


def program(body, width=W, height=H):
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return f"@production(width={width}, height={height}, fps={FPS}, background=\"#204060\")\ndef build(p):\n{lines}\n"


async def run(body, edits=None, rules=None, **kw):
    return await run_program(program_source=program(body, **kw), slots=SLOTS, edits=edits, rules=rules)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


@pytest.fixture
def store(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=2)
    frames.use_renderer(r)
    yield r
    frames.use_renderer(None)


# ---- styles --------------------------------------------------------------------------------------

def test_a_style_is_its_look_then_the_program_then_the_hand():
    style, warn = looks.style_of("neon", {"weight": 800, "glow": {"color": "#00E0FF"}},
                                 {"glow": {"size": 0.8}, "tracking": "wide"})
    assert style["glow"] == {"color": "#00E0FF", "size": 0.8, "strength": 1.2}
    assert style["weight"] == 800 and style["fill"] == "#FFFFFF"
    assert warn == ["text: the hand-set tracking is not usable and was set aside"]
    # A part turned off by the program stays off; one set by hand comes back with its defaults.
    off, _ = looks.style_of("plain", {"shadow": False})
    assert off["shadow"] is None
    back, _ = looks.style_of("plain", {"shadow": False}, {"shadow": {"blur": 0.2}})
    assert back["shadow"]["blur"] == 0.2 and back["shadow"]["opacity"] == 0.55


def test_old_names_still_work_and_weights_fit_the_font():
    assert looks.look_name("box") == "pill" and looks.look_name("shadow") == "plain" and looks.look_name("x") is None
    style, _ = looks.style_of("plain", {"font": "LiberationSerif-Bold"})
    assert (style["font"], style["weight"]) == ("Liberation Serif", 700)
    style, _ = looks.style_of("plain", {"font": "Bebas Neue", "weight": 900})
    assert style["weight"] == 400  # Bebas has one weight


@pytest.mark.parametrize("given, needle", [
    ({"fill": "red"}, "#1A2B3C"),
    ({"fill": {"colors": ["#FF0000"]}}, "two to five"),
    ({"fill": {"gradient": "plaid"}}, "sunset"),
    ({"stroke": {"thickness": 2}}, "its settings: paint, width, behind"),
    ({"shadow": {"blur": 9}}, "from 0 to 1"),
    ({"emphasis": [{"text": "x"}]}, "words"),
    ({"font": "Comic Sans"}, "Inter"),
    ({"sparkle": True}, "a style has"),
])
def test_bad_settings_say_what_is_wrong(given, needle):
    with pytest.raises(looks.StyleError) as e:
        looks.style_of("plain", given)
    assert needle in str(e.value)


def test_gradients_named_and_listed():
    style, _ = looks.style_of("plain", {"fill": {"gradient": "sunset", "direction": "vertical"}})
    assert style["fill"] == {"colors": looks.GRADIENTS["sunset"], "direction": "vertical"}
    assert looks.first_color(style["fill"]) == "#FF6B6B"


def test_every_font_is_installed():
    assert set(looks.FONTS) <= graphics.installed_families()
    roles = {f["role"] for f in looks.font_catalog()}
    assert roles == set(looks.FONT_ROLES)


def test_auto_colors_set_words_off_from_the_picture():
    light = looks.resolved(looks.style_of("outline")[0])
    dark = looks.resolved(looks.style_of("outline", {"fill": "#222222"})[0])
    assert light["stroke"]["paint"] == "#0C0C0E" and dark["stroke"]["paint"] == "#FFFFFF"
    assert looks.resolved(looks.style_of("plain", {"fill": "#222222"})[0])["shadow"]["color"] == "#FFFFFF"


# ---- the program ---------------------------------------------------------------------------------

async def test_text_takes_every_setting_from_the_program():
    tl = await run('''
a = p.shot("a", "a", dur=2)
p.text("t", "The quiet part", over=a, style="title", look="editorial", font="Playfair Display", weight=900,
       italic=False, tracking=40, line_height=1.1, wrap=0.6, fill={"gradient": "gold"},
       stroke={"width": 0.05}, shadow={"blur": 0.2}, box={"lines": False}, glow=True,
       long_shadow={"length": 0.3}, knockout=False, caps=True,
       emphasis=[{"words": "quiet", "fill": "#FF4D2E", "weight": 400}])
''')
    t = items(tl)["t"]
    s = t["look_style"]
    assert t["draw"] == "doodla" and t["look"] == "editorial" and t["font"] == "Playfair Display"
    assert (s["weight"], s["italic"], s["tracking"], s["line_height"], s["wrap"], s["caps"]) == (900, False, 40, 1.1, 0.6, True)
    assert s["fill"]["colors"] == looks.GRADIENTS["gold"] and t["color"] == "#F1C40F"
    assert s["box"]["lines"] is False and s["glow"] and s["long_shadow"]["length"] == 0.3
    assert s["emphasis"] == [{"words": "quiet", "fill": "#FF4D2E", "weight": 400}]
    assert tl["rules"] == RULES >= 6


async def test_a_bad_setting_stops_the_program_at_its_line():
    with pytest.raises(ProductionProgramError) as e:
        await run('a = p.shot("a", "a", dur=2)\np.text("t", "hi", over=a, glow={"radius": 3})')
    assert "glow has no radius" in e.value.message and e.value.line == 4
    with pytest.raises(ProductionProgramError) as e:
        await run('a = p.shot("a", "a", dur=2)\np.text("t", "hi", over=a, look="sparkly")')
    assert "lower_third" in e.value.message


async def test_hand_style_edits_go_over_the_program_and_a_hand_look_starts_over():
    body = 'a = p.shot("a", "a", dur=2)\np.text("t", "hi", over=a, look="neon", weight=300)'
    t = items(await run(body, {"overrides": {"t": {"style": {"glow": {"color": "#00FF88"}, "italic": True}}}}))["t"]
    assert t["look_style"]["glow"]["color"] == "#00FF88" and t["look_style"]["italic"] and t["look_style"]["weight"] == 300
    assert "style" in t["edited"]
    t = items(await run(body, {"overrides": {"t": {"look": "pill"}}}))["t"]
    assert t["look"] == "pill" and t["look_style"]["glow"] is None and t["look_style"]["weight"] == 700
    tl = await run(body, {"overrides": {"t": {"style": {"glow": {"color": "nope"}}}}})
    assert items(tl)["t"]["look_style"]["glow"]["color"] == "#FF3FD8" and any("set aside" in w for w in tl["warnings"])


async def test_a_lower_third_sits_at_the_left():
    t = items(await run('a = p.shot("a", "a", dur=2)\np.text("t", "Maya Okafor", over=a, look="lower_third")'))["t"]
    assert t["align"] == "left"


async def test_older_videos_map_their_words_onto_doodla():
    """Words in a video saved before rules 6 are drawn by doodla too, in the font and look they had."""
    body = 'a = p.shot("a", "a", dur=2)\np.text("t", "hi", over=a, look="box")\np.text("u", "yo", over=a)'
    it = items(await run(body, rules=5))
    t, u = it["t"], it["u"]
    assert (t["draw"], t["look"], t["font"], t["look_style"]["weight"]) == ("doodla", "pill", "Liberation Sans", 700)
    assert (u["look"], u["font"]) == ("plain", "Liberation Sans")  # the old default look ("shadow") is Plain
    assert items(await run(body))["u"]["font"] == "Inter"  # today's default
    # An old look picked by hand keeps the old font; a new one starts over from its own.
    t = items(await run(body, {"overrides": {"t": {"look": "outline"}}}, rules=5))["t"]
    assert (t["look"], t["font"]) == ("outline", "Liberation Sans")
    t = items(await run(body, {"overrides": {"t": {"look": "editorial"}}}, rules=5))["t"]
    assert (t["look"], t["font"]) == ("editorial", "Fraunces")
    t = items(await run(body, {"overrides": {"t": {"style": {"weight": 400}}}}, rules=5))["t"]
    assert t["look_style"]["weight"] == 400
    # An old look saved by hand keeps the program's color as well as its font.
    red = 'a = p.shot("a", "a", dur=2)\np.text("r", "hi", over=a, color="#FF0000")'
    r = items(await run(red, {"overrides": {"r": {"look": "box"}}}, rules=5))["r"]
    assert (r["look"], r["look_style"]["fill"], r["font"]) == ("pill", "#FF0000", "Liberation Sans")
    # Words that were drawn the new way already keep what they asked for: a look's own font, an italic file.
    e = items(await run('a = p.shot("a", "a", dur=2)\np.text("e", "hi", over=a, look="editorial")', rules=5))["e"]
    assert e["font"] == "Fraunces" and e["look_style"]["italic"]
    i = items(await run('a = p.shot("a", "a", dur=2)\np.text("i", "hi", over=a, font="LiberationSans-BoldItalic")',
                        rules=5))["i"]
    assert (i["font"], i["look_style"]["weight"], i["look_style"]["italic"]) == ("Liberation Sans", 700, True)


# ---- layout, keys and the cache ------------------------------------------------------------------

def _spec(**kw):
    style, _ = looks.style_of(kw.pop("look", "plain"), kw.pop("given", None))
    base = {"text": "Make it move", "style": style, "font_size": 60, "align": "center", "kind": "title", "position": None}
    base.update(kw)
    return base


def test_layout_places_words_and_cuts_runs_at_emphasis():
    lay = graphics.layout(_spec(given={"emphasis": [{"words": "it", "weight": 900}]}), 1280, 720)
    runs = lay["lines"][0]["runs"]
    assert [r["text"] for r in runs] == ["Make ", "it", " move"] and runs[1]["weight"] == 900
    w = lay["words"]
    assert abs(w["x"] + w["w"] / 2 - 640) < 1 and abs(w["y"] + w["h"] / 2 - 360) < 1
    r = lay["rect"]
    assert r["x"] <= w["x"] and r["x"] + r["w"] >= w["x"] + w["w"]
    # A glow reaches further than plain words.
    assert graphics.layout(_spec(look="neon"), 1280, 720)["rect"]["w"] > r["w"]
    left = graphics.layout(_spec(kind="caption", align="left"), 1280, 720)["words"]
    assert abs(left["x"] - 0.06 * 1280) < 1 and left["y"] > 500


def test_frame_keys_follow_the_pixels_not_the_timing():
    item = {"text": "Hello", "look_style": looks.style_of("plain")[0], "font_size": 40, "align": "center",
            "style": "title", "placed": None, "start": 0.0, "duration": 2.0}
    frames.plan_item(item, 1920, 1080)
    later = dict(item, start=5.0, duration=9.0)
    frames.plan_item(later, 1920, 1080)
    other = dict(item, text="Hello!")
    frames.plan_item(other, 1920, 1080)
    assert item["frames"]["full"] == later["frames"]["full"] != other["frames"]["full"]
    again = dict(item)
    frames.plan_item(again, 1920, 1080)  # planning twice names the same frames
    assert again["frames"] == item["frames"]
    # Still words are one frame for their whole length, in two sizes; a small video draws one size.
    assert len(item["frames"]["full"]) == 1 and item["frames"]["low_scale"] == 0.5 and item["frames"]["low"]
    small = dict(item)
    frames.plan_item(small, 640, 360)
    assert small["frames"]["low"] is None and small["frames"]["full"] != item["frames"]["full"]


def test_the_queue_puts_the_playhead_and_a_scrub_first():
    r = frames.Renderer(frames.Store("/nonexistent"), workers=1)
    near_low = frames.Job("a", {}, {}, 0.5, True, [(10.0, 11.0)])
    near_full = frames.Job("b", {}, {}, 1.0, False, [(10.0, 11.0)])
    far_low = frames.Job("c", {}, {}, 0.5, True, [(40.0, 41.0)])
    scrub_full = frames.Job("d", {}, {}, 1.0, False, [(40.0, 41.0)])
    order = sorted([far_low, near_full, scrub_full, near_low], key=lambda j: r._priority(j, 10.5, None))
    assert [j.key for j in order] == ["a", "b", "c", "d"]
    order = sorted([far_low, near_full, scrub_full, near_low], key=lambda j: r._priority(j, 40.2, 40.2))
    assert [j.key for j in order][:2] == ["c", "d"]


async def test_frames_are_drawn_behind_and_reported(store):
    tl = await run('''
a = p.shot("a", "a", dur=30)
p.text("early", "Early", at=0, dur=1, style="title")
p.text("late", "Late", at=25, dur=1, style="title", look="neon")
''', width=1280, height=720)
    jobs = frames.plan_timeline(tl)
    token = tl["frames_token"]
    late = items(tl)["late"]["frames"]
    assert store.focus(token, 25.5, exact=True)
    store.wait(late["low"] + late["full"], timeout=60)
    deadline = time.monotonic() + 60
    while (s := store.status(token))["next"] < s["total"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert s["total"] == len(jobs) == 4 and not s["failed"] and len(set(s["ready"])) == 4
    assert store.status(token, since=4)["ready"] == []
    png = Image.open(store.store.path(late["full"][0]))
    assert png.mode == "RGBA" and png.size == (late["rect"]["w"], late["rect"]["h"])
    low = Image.open(store.store.path(late["low"][0]))
    assert abs(low.size[0] - late["rect"]["w"] * 0.75) <= 1
    # Planning the same timeline again finds what is on disk.
    assert store.register(frames.plan_timeline(tl)) == token and store.status(token)["next"] == 4


def test_the_oldest_frames_go_when_the_folder_is_full(tmp_path):
    s = frames.Store(tmp_path / "f", max_bytes=10_000)
    keys = [f"{n:032x}" for n in range(8)]
    for n, k in enumerate(keys):
        p = s.path(k)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 2000)
        t = 1_000_000 + n
        import os
        os.utime(p, (t, t))
    s.touch(keys[0])  # used just now: kept
    assert s.evict() == 4
    assert s.has(keys[0]) and not s.has(keys[1]) and s.has(keys[7])


# ---- the same pixels in the player and the file --------------------------------------------------

pytestmark_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


@pytestmark_ffmpeg
async def test_exported_frames_match_what_the_player_shows(store, tmp_path):
    body = '''
c = p.card("bg", dur=2, color="#204060")
p.text("t", "Make it move", over=c, style="title", look="neon", fade=0.5, emphasis=["move"])
'''
    src = ("@production(width=320, height=180, fps=24, background=\"#204060\")\ndef build(p):\n"
           + "\n".join("    " + ln for ln in body.strip().splitlines()) + "\n")
    tl = await run_program(program_source=src, slots={}, edits=None)
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={}, out_path=out)
    t = items(tl)["t"]
    fr = t["frames"]
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    size = 320 * 180 * 3
    got = [np.frombuffer(raw[i:i + size], np.uint8).reshape(180, 320, 3).astype(float) for i in range(0, len(raw), size)]
    png = np.asarray(Image.open(store.store.path(fr["full"][0])).convert("RGBA")).astype(float)
    x, y, w, h = (fr["rect"][k] for k in ("x", "y", "w", "h"))
    bg = np.array([0x20, 0x40, 0x60], float)
    # What the player does: the frame at its rect, at the item's opacity at that time, over the card.
    for k in (3, 6, 12, 24, 40):
        tsec = k / 24
        opacity = min(1.0, tsec / t["fade_in"], (t["duration"] - tsec) / t["fade_out"])
        a = png[..., 3:4] / 255 * opacity
        want = np.broadcast_to(bg, (180, 320, 3)).copy()
        want[y:y + h, x:x + w] = png[..., :3] * a + bg * (1 - a)
        diff = np.abs(got[k] - want)
        assert diff.mean() < 2.0 and np.percentile(diff, 99) < 24, (k, diff.mean(), np.percentile(diff, 99))


def test_leftover_folders_go_and_frames_gone_while_waiting_are_drawn_again(store, tmp_path):
    item = {"id": "t", "text": "Hello", "look_style": looks.style_of("plain")[0], "font_size": 40, "align": "center",
            "style": "title", "placed": None, "start": 0.0, "duration": 1.0}
    jobs = frames.plan_item(item, 640, 360)
    store.register(jobs)
    key = item["frames"]["full"][0]
    store.wait([key], timeout=60)
    # Taken by the cache making room: asked for again, it is drawn again rather than waited on forever.
    store.store.path(key).unlink()
    store.wait([key], timeout=60)
    assert store.store.path(key).is_file()
    old = store.store.root / "seq" / "abc"
    old.mkdir(parents=True)
    (old / "000000.png").write_bytes(b"x")
    store.store.max_bytes = 1
    store.store.evict()
    assert not (store.store.root / "seq").exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
async def test_an_element_starting_on_a_frame_shows_its_first_frame_there(store, tmp_path):
    # A counter that shows its frame number: frame k of the element is the number k.
    src = ('@production(width=320, height=180, fps=24, background="#000000")\ndef build(p):\n'
           '    p.card("a", dur=2, color="#000000")\n'
           '    p.counter("n", 0, 23, at=2/24, dur=1, separator=False, motion={"progress": [(0, 0, "linear"), (23/24, 1, "linear")]})\n')
    tl = await run_program(program_source=src, slots={}, edits=None)
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={}, out_path=out)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         check=True, capture_output=True).stdout
    got = [np.frombuffer(raw[i:i + 320 * 180], np.uint8).reshape(180, 320).astype(float) for i in range(0, len(raw), 320 * 180)]
    n = [i for t in tl["tracks"] for i in t["items"] if i["id"] == "n"][0]
    fr = n["frames"]
    r = fr["rect"]

    def drawn(j):
        im = np.asarray(Image.open(store.store.path(fr["full"][frames._frame_at(fr, j / 24)])).convert("RGBA")).astype(float)
        return (im[..., :3] @ np.array([0.299, 0.587, 0.114])) * im[..., 3] / 255

    def shown(k):
        return got[k][r["y"]:r["y"] + r["h"], r["x"]:r["x"] + r["w"]]

    assert shown(1).max() < 30  # nothing yet
    for k in (2, 3, 13, 25):
        here = np.abs(shown(k) - drawn(k - 2)).mean()
        assert here < 3, (k, here)
        if k < 25:
            assert here < np.abs(shown(k) - drawn(k - 1)).mean()
    assert shown(26).max() < 30  # gone after its last frame
