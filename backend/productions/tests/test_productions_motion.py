"""Motion of drawn elements: easing, presets, the program API, frames over time and export parity."""

import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from productions import frames, motion
from productions.render import render_timeline
from productions.runner import ProductionProgramError, run_program


def program(body, w=640, h=360, fps=24):
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return f"@production(width={w}, height={h}, fps={fps}, background=\"#204060\")\ndef build(p):\n{lines}\n"


VOICE = {"line": {"kind": "audio", "takes": [{"id": "v1", "media_id": 9, "media_hash": "h9", "label": "voice", "marks": {},
                                             "duration": 4.0, "has_audio": True, "said": "Fresh food every single night",
                                             "sound": {"lufs": -18, "from": 0.5, "to": 3.5}}]},
         "music": {"kind": "audio", "takes": [{"id": "m1", "media_id": 8, "media_hash": "h8", "label": "music", "marks": {},
                                              "duration": 10.0, "has_audio": True, "effect": True,
                                              "rhythm": {"bpm": 120, "beats": [0.5 * i for i in range(20)]}}]}}


async def run(body, edits=None, slots=None, **kw):
    return await run_program(program_source=program(body, **kw), slots=slots or VOICE, edits=edits)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


@pytest.fixture
def store(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=2)
    frames.use_renderer(r)
    yield r
    frames.use_renderer(None)


def test_eases_end_where_they_should():
    for e in motion.EASES:
        assert motion.ease(e, 0) == pytest.approx(0, abs=1e-9) and motion.ease(e, 1) == pytest.approx(1, abs=1e-9)
    assert motion.ease("overshoot", 0.6) > 1 and motion.ease("anticipate", 0.2) < 0
    keys = [[0, 0.6, "linear"], [0.5, 1.0, "overshoot"], [-0.4, 1.0, "linear"], [-0.0001, 0.0, "in"]]
    assert motion.value(keys, 0.25, 3.0, 1.0) == pytest.approx(1.035079, abs=1e-5)
    assert motion.value(keys, 2.8, 3.0, 1.0) == pytest.approx(0.874906, abs=1e-5)
    assert motion.value([[0, "#000000", "linear"], [1, "#FFFFFF", "linear"]], 0.5, 1, "#000000") == "#808080"


def test_a_color_stays_a_color_when_its_ease_overshoots():
    for how in ("overshoot", "anticipate"):
        for t in (0.1, 0.2, 0.5, 0.8, 0.9):
            v = motion.value([[0, "#FFFFFF", "linear"], [1, "#000000", how]], t, 3.0, "#FFFFFF")
            assert motion.check_keys("color", [[0, v]], "t")[0][1] == v
    assert motion.value([[0, "#FFFFFF", "linear"], [1, "#000000", "overshoot"]], 0.8, 3.0, "#FFFFFF") == "#000000"
    assert motion.value([[0, "#102030", "linear"], [1, "#304050", "linear"]], 0.5, 3.0, "#FFFFFF") == "#203040"


def test_presets_write_keyframes():
    keys, by, given = motion.preset("enter", {"kind": "slide", "from": "left", "dur": 0.4}, "t")
    assert keys["x"] == [[0.0, -0.06, "linear", "enter"], [0.4, 0.0, "out", "enter"]] and keys["opacity"][0][1] == 0.0 and by is None
    keys, by, _ = motion.preset("exit", "fade", "t")
    assert keys["opacity"] == [[-0.5, 1.0, "linear", "exit"], [-0.0001, 0.0, "in", "exit"]]
    keys, by, _ = motion.preset("enter", "words", "t")
    assert by == "words" and keys["reveal"][-1][1] == 1.0
    with pytest.raises(motion.MotionError, match="typewriter"):
        motion.preset("exit", "typewriter", "t")


async def test_the_program_sets_motion_and_hand_edits_go_over_it():
    body = '''
a = p.card("a", dur=3)
t = p.text("t", "Hello", over=a, style="title", enter="pop", exit="fade", motion={"rotation": [(0, -6), (0.8, 0, "overshoot")]})
'''
    m = items(await run(body))["t"]["motion"]
    assert set(m["keys"]) == {"opacity", "scale", "rotation"} and m["enter"]["kind"] == "pop" and m["exit"]["kind"] == "fade"
    # By hand: another way in, no way out, and one property's keys; the program's turn stays.
    hand = {"overrides": {"t": {"motion": {"enter": {"kind": "slide", "from": "up"}, "exit": None,
                                           "keys": {"opacity": [[0, 0.5, "linear"]]}}}}}
    m = items(await run(body, hand))["t"]["motion"]
    assert m["enter"]["kind"] == "slide" and "exit" not in m and m["keys"]["opacity"] == [[0.0, 0.5, "linear"]]
    assert m["keys"]["rotation"][0][1] == -6 and "y" in m["keys"] and "scale" not in m["keys"]
    bad = await run(body, {"overrides": {"t": {"motion": {"keys": {"wobble": [[0, 1]]}}}}})
    assert items(bad)["t"]["motion"]["enter"]["kind"] == "pop" and any("set aside" in w for w in bad["warnings"])


@pytest.mark.parametrize("arg, needle", [
    ('enter="spin"', "fade, slide"),
    ('motion={"scale": [(0, -1)]}', "from 0 to 20"),
    ('motion={"opacity": [(0, 1, "bouncy")]}', "smooth"),
    ('enter={"kind": "fade", "speed": 2}', "kind, dur, from"),
])
async def test_bad_motion_says_what_is_wrong(arg, needle):
    with pytest.raises(ProductionProgramError) as e:
        await run(f'a = p.card("a", dur=3)\np.text("t", "Hi", over=a, {arg})')
    assert needle in e.value.message


async def test_words_follow_the_voice_and_kick_on_the_beats():
    body = '''
a = p.card("a", dur=4)
line = p.audio("vo", "line", at=0)
w = p.text("w", "Fresh food every single night", over=a, enter={"kind": "words", "follow": line})
t = p.text("t", "Tonight", over=a, style="title")
p.move(t, scale=p.pulse(p.beats("music"), of=t))
'''
    it = items(await run(body))
    times = it["w"]["motion"]["times"]
    assert len(times) == 5 and times[0] == pytest.approx(0.5) and times == sorted(times) and times[-1] < 3.5
    sc = it["t"]["motion"]["keys"]["scale"]
    assert sc[0] == [0.0, 1.08, "snappy"] and sc[1] == [0.25, 1.0, "smooth"] and len(sc) == 16
    # With nothing said in it to follow, they come in one after the other on their own.
    tl = await run('a = p.card("a", dur=4)\nm = p.audio("m", "music", at=0)\np.text("w", "x", over=a, enter={"kind": "words", "follow": m})')
    assert "times" not in items(tl)["w"]["motion"] and "the words of 'm' are not known" in tl["warnings"][0]


async def test_frames_only_differ_where_the_drawing_changes(store):
    tl = await run('''
a = p.card("a", dur=2)
p.text("still", "Still", over=a, style="title", enter="pop", exit="slide")
p.text("typed", "Typed", over=a, enter={"kind": "typewriter", "dur": 0.5})
''')
    frames.plan_timeline(tl)
    it = items(tl)
    still, typed = it["still"]["frames"], it["typed"]["frames"]
    # Moving it is the compositor's: one drawn frame. Typing draws a frame per letter, then the rest.
    assert len(still["full"]) == 1 and still["moves"] is True
    assert typed["moves"] is False and len(typed["full"]) == 6 and typed["at"][0] == 0.0
    assert len(set(typed["full"])) == len(typed["full"]) and typed["full"][-1] != typed["full"][0]


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


def _decode(path, w, h):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    n = w * h * 3
    return [np.frombuffer(raw[i:i + n], np.uint8).reshape(h, w, 3).astype(float) for i in range(0, len(raw), n)]


@ffmpeg
async def test_moving_and_typed_titles_export_as_the_player_shows_them(store, tmp_path):
    W, H = 640, 360
    tl = await run('''
a = p.card("a", dur=2, color="#204060")
p.text("t", "Make it move", over=a, style="title", look="neon", enter="pop", exit={"kind": "slide", "from": "right"},
       motion={"rotation": [(0, -10), (1.0, 0)]})
b = p.card("b", dur=1.5, color="#204060")
p.text("ty", "Typed out", over=b, style="title", enter={"kind": "typewriter", "dur": 0.6})
''', slots={})
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={}, out_path=out)
    got = _decode(out, W, H)
    it = items(tl)
    bg = np.array([0x20, 0x40, 0x60], float)

    def player(item, k):
        """What the player draws at timeline frame k: the frame picked for that time, moved by the same numbers."""
        fr = item["frames"]
        dt = k / 24 - item["start"]
        key = fr["full"][frames._frame_at(fr, dt)]
        tr = frames.transform_at(item, dt, W, H)
        canvas = np.broadcast_to(bg, (H, W, 3)).copy()
        o = frames.origin_of(item)
        full = {"x": 0, "y": 0, "w": W, "h": H}
        dst = tmp_path / f"p{k}.png"
        frames.composite(store.store.path(key), fr["rect"], full, {kk: round(v, 4) for kk, v in tr.items()}, o, dst)
        im = np.asarray(Image.open(dst).convert("RGBA")).astype(float)
        a = im[..., 3:4] / 255
        return im[..., :3] * a + canvas * (1 - a)

    for item, ks in ((it["t"], (2, 5, 12, 30, 41, 46)), (it["ty"], (49, 52, 56, 70))):
        for k in ks:
            # Brightness: the file halves the color detail, the brightness is what the eye checks.
            luma = np.array([0.299, 0.587, 0.114])
            diff = np.abs(got[k] @ luma - player(item, k) @ luma)
            assert diff.mean() < 1.5 and np.percentile(diff, 99.5) < 24, (item["id"], k, diff.mean(), np.percentile(diff, 99.5))


async def test_every_keyframe_of_a_moved_property_taken_out_by_hand():
    body = '''
a = p.card("a", dur=3)
t = p.text("t", "Tonight", over=a, style="title")
p.move(t, scale=p.pulse(p.beats("music"), of=t))
'''
    tl = await run(body, {"overrides": {"t": {"motion": {"keys": {"scale": []}}}}})
    assert items(tl)["t"]["motion"] is None or "scale" not in items(tl)["t"]["motion"]["keys"]
    tl = await run('a = p.card("a", dur=3)\np.text("t", "Hi", over=a, enter="pop")',
                   {"overrides": {"t": {"motion": {"keys": {"scale": [], "opacity": []}}}}})
    # Nothing moves, and the way in is still the one chosen.
    m = items(tl)["t"]["motion"]
    assert m["keys"] == {} and m["enter"]["kind"] == "pop"
    assert motion.values(m, 0.0, 3.0, motion.MOVED) == {"x": 0.0, "y": 0.0, "scale": 1.0, "rotation": 0.0, "opacity": 1.0}
    tl = await run('a = p.card("a", dur=3)\np.text("t", "Hi", over=a)', {"overrides": {"t": {"motion": {"keys": {"opacity": []}}}}})
    assert items(tl)["t"]["motion"] is None


async def test_a_keyframe_keeps_where_it_came_from():
    body = 'a = p.card("a", dur=3)\np.text("t", "Hi", over=a, enter="pop", exit="fade")'
    keys = items(await run(body))["t"]["motion"]["keys"]
    assert [k[3] for k in keys["opacity"]] == ["enter", "enter", "exit", "exit"]
    # Changed by hand, one added, and a list from before there were marks.
    hand = {"scale": [[0.2, 0.4, "smooth", "enter"], [0.5, 0.9, "smooth", "hand"], [1, 1, "in", "enter"]], "rotation": [[0, 5, "smooth"]]}
    tl = await run(body, {"overrides": {"t": {"motion": {"keys": hand}}}})
    assert items(tl)["t"]["motion"]["keys"]["scale"] == [[0.2, 0.4, "smooth", "enter"], [0.5, 0.9, "smooth", "hand"], [1.0, 1.0, "in", "enter"]]
    assert items(tl)["t"]["motion"]["keys"]["rotation"] == [[0.0, 5.0, "smooth"]]
    # The mark moves nothing, and draws nothing anew.
    plain = {p: [k[:3] for k in ks] for p, ks in hand.items()}
    assert motion.value(hand["scale"], 0.7, 3.0, 1.0) == motion.value(plain["scale"], 0.7, 3.0, 1.0)
    bad = await run(body, {"overrides": {"t": {"motion": {"keys": {"scale": [[0, 1, "in", "someone"]]}}}}})
    assert any("not usable" in w for w in bad["warnings"])


async def test_words_by_hand_can_come_in_each_at_its_moment():
    body = 'a = p.card("a", dur=3)\np.text("t", "Look here now", over=a)'
    tl = await run(body, {"overrides": {"t": {"motion": {"enter": {"kind": "words", "dur": 0.9}, "times": [0.1, 0.6, 1.4]}}}})
    m = items(tl)["t"]["motion"]
    assert m["times"] == [0.1, 0.6, 1.4] and m["by"] == "words" and "reveal" not in m["keys"]
    bad = await run(body, {"overrides": {"t": {"motion": {"enter": {"kind": "words"}, "times": ["soon"]}}}})
    assert any("not usable" in w for w in bad["warnings"])
